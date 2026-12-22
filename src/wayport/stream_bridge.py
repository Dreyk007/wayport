# SPDX-License-Identifier: GPL-3.0-or-later
"""Verified AF_VSOCK accept and header-aware bidirectional socket stream bridge."""

from __future__ import annotations

import contextlib
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from typing import Any, cast

from wayport.constants import (
    IDLE_INHIBIT_MASK,
    LEGACY_WAYPIPE_PROTOCOL_MASKS,
    MSG_NOSIGNAL,
    STREAM_CHUNK_SIZE,
    STREAM_MASK_FLUSH_TIMEOUT_SEC,
    TransportError,
)

MODERN_WAYPIPE_MIN_VERSION: tuple[int, int] = (0, 10)
_WAYPIPE_VERSION_CACHE: dict[str, tuple[int, ...] | None] = {}


def parse_waypipe_version(raw_output: str) -> tuple[int, ...] | None:
    """Extracts a semantic version tuple from `waypipe --version` output."""
    match = re.search(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b", raw_output or "")
    if not match:
        return None
    parts = [int(match.group(1)), int(match.group(2))]
    if match.group(3) is not None:
        parts.append(int(match.group(3)))
    return tuple(parts)


def clear_waypipe_version_cache() -> None:
    _WAYPIPE_VERSION_CACHE.clear()


def detect_host_waypipe_version(
    waypipe_bin: str = "waypipe",
    *,
    use_cache: bool = True,
) -> tuple[int, ...] | None:
    resolved = waypipe_bin if os.sep in waypipe_bin else shutil.which(waypipe_bin)
    if not resolved:
        return None
    if use_cache and resolved in _WAYPIPE_VERSION_CACHE:
        return _WAYPIPE_VERSION_CACHE[resolved]
    try:
        result = subprocess.run(
            [resolved, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3.0,
            check=False,
        )
        version = parse_waypipe_version(result.stdout or "")
    except (OSError, subprocess.SubprocessError):
        version = None
    if use_cache:
        _WAYPIPE_VERSION_CACHE[resolved] = version
    return version


def should_mask_legacy_waypipe_protocols(
    *,
    enabled: bool,
    host_waypipe_version: tuple[int, ...] | None,
) -> bool:
    """Returns True only when legacy protocol masking is enabled and host waypipe is < 0.10."""
    return bool(
        enabled
        and host_waypipe_version is not None
        and host_waypipe_version < MODERN_WAYPIPE_MIN_VERSION
    )


def build_protocol_masks(
    *,
    mask_idle_inhibit: bool = True,
    mask_legacy_protocols: bool = True,
) -> tuple[tuple[bytes, bytes], ...]:
    """Builds the active Host -> Guest Wayland wire masks for uncompressed streams."""
    masks: list[tuple[bytes, bytes]] = []
    if mask_idle_inhibit:
        masks.append(IDLE_INHIBIT_MASK)
    if mask_legacy_protocols:
        masks.extend(LEGACY_WAYPIPE_PROTOCOL_MASKS)
    return tuple(masks)


def accept_verified_vsock(
    server_sock: socket.socket,
    *,
    expected_cid: int | None,
    timeout: float = 15.0,
) -> tuple[socket.socket, tuple[Any, ...]]:
    """Accepts one AF_VSOCK connection whose peer CID matches `expected_cid` (`SEC-1`)."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportError(
                f"Timed out waiting for verified guest VSOCK connection "
                f"(expected CID {expected_cid})."
            )
        with contextlib.suppress(OSError, AttributeError):
            server_sock.settimeout(remaining)
        try:
            conn, addr = server_sock.accept()
        except TimeoutError as exc:
            raise TransportError(
                f"Timed out waiting for verified guest VSOCK connection "
                f"(expected CID {expected_cid})."
            ) from exc
        except OSError as exc:
            raise TransportError(f"Failed to accept AF_VSOCK connection: {exc}") from exc
        if expected_cid is not None and isinstance(addr, tuple) and len(addr) >= 1:
            peer_cid = addr[0]
            if peer_cid != expected_cid:
                with contextlib.suppress(OSError):
                    conn.close()
                print(
                    f"[SECURITY] Rejected AF_VSOCK connection from unexpected peer CID {peer_cid} "
                    f"(expected {expected_cid})",
                    file=sys.stderr,
                )
                continue
        return conn, cast(tuple[Any, ...], addr)


def _sendall_nosig(sock: socket.socket, data: bytes) -> None:
    if not data:
        return
    view = memoryview(data)
    total = 0
    length = len(view)
    while total < length:
        sent = sock.send(view[total:], MSG_NOSIGNAL) if MSG_NOSIGNAL else sock.send(view[total:])
        if sent == 0:
            raise BrokenPipeError("socket connection broken")
        total += int(sent)


def _select_readable(sock: socket.socket, timeout: float) -> bool:
    try:
        ready, _, _ = select.select([sock], [], [], timeout)
    except (OSError, ValueError, TypeError, AttributeError):
        return True
    return bool(ready)


def _longest_needle_prefix_suffix(
    data: bytearray,
    needles: Sequence[bytes],
    max_needle_len: int,
) -> int:
    limit = min(len(data), max_needle_len - 1)
    if limit <= 0 or not needles:
        return 0
    for k in range(limit, 0, -1):
        tail = bytes(data[-k:])
        for needle in needles:
            if needle.startswith(tail):
                return k
    return 0


def pump_socket_stream(
    src: socket.socket,
    dst: socket.socket,
    *,
    masks: Sequence[tuple[bytes, bytes]] = (),
    replacements: Sequence[tuple[bytes, bytes]] | None = None,
    mask_idle_inhibit: bool = False,
    chunk_size: int = STREAM_CHUNK_SIZE,
    flush_timeout: float = STREAM_MASK_FLUSH_TIMEOUT_SEC,
    debug_label: str = "",
    debug: bool = False,
) -> None:
    """Forwards bytes from `src` to `dst` until EOF, applying wire masks safely.

    A trailing suffix is held back only when it is an exact proper prefix of an active
    needle; bulk non-matching data flushes immediately with zero `select()` wait.
    """
    if replacements is not None:
        active_masks: tuple[tuple[bytes, bytes], ...] = tuple(replacements)
    elif masks:
        active_masks = tuple(masks)
    elif mask_idle_inhibit:
        active_masks = (IDLE_INHIBIT_MASK,)
    else:
        active_masks = ()
    needles: tuple[bytes, ...] = tuple(needle for needle, _ in active_masks)
    max_needle_len = max((len(needle) for needle in needles), default=0)
    pending = bytearray()
    total_bytes = 0
    err_note = ""
    try:
        while True:
            if (
                pending
                and not _select_readable(src, 0.0)
                and not _select_readable(src, flush_timeout)
            ):
                # Drain already-arrived follow-up bytes without sleeping; only wait
                # briefly for a split needle when the source is momentarily idle.
                _sendall_nosig(dst, bytes(pending))
                total_bytes += len(pending)
                pending.clear()
            try:
                chunk = src.recv(chunk_size)
            except (OSError, ValueError) as exc:
                err_note = f" ({type(exc).__name__}: {exc})"
                break
            if not chunk:
                if pending:
                    _sendall_nosig(dst, bytes(pending))
                    total_bytes += len(pending)
                    pending.clear()
                break
            if not active_masks:
                _sendall_nosig(dst, chunk)
                total_bytes += len(chunk)
                continue
            buf = bytearray(pending)
            pending.clear()
            buf.extend(chunk)
            for needle, replacement in active_masks:
                if needle in buf:
                    buf = buf.replace(needle, replacement)
            keep = _longest_needle_prefix_suffix(buf, needles, max_needle_len)
            if keep:
                if len(buf) > keep:
                    to_send = bytes(buf[:-keep])
                    pending.extend(buf[-keep:])
                else:
                    to_send = b""
                    pending.extend(buf)
            else:
                to_send = bytes(buf)
            if to_send:
                _sendall_nosig(dst, to_send)
                total_bytes += len(to_send)
    except OSError as exc:
        err_note = f" ({type(exc).__name__}: {exc})"
    finally:
        with contextlib.suppress(OSError):
            dst.shutdown(socket.SHUT_WR)
        if debug and debug_label:
            with contextlib.suppress(OSError):
                print(
                    f"[WAYPORT-DEBUG] bridge {debug_label} ended after {total_bytes}B{err_note}",
                    file=sys.stderr,
                )


class SocketStreamBridge:
    """Bridges two connected sockets bidirectionally with Host -> Guest wire masking."""

    def __init__(
        self,
        guest_sock: socket.socket,
        host_sock: socket.socket,
        *,
        masks: Sequence[tuple[bytes, bytes]] = (),
        replacements: Sequence[tuple[bytes, bytes]] | None = None,
        mask_idle_inhibit: bool = False,
        chunk_size: int = STREAM_CHUNK_SIZE,
        flush_timeout: float = STREAM_MASK_FLUSH_TIMEOUT_SEC,
        debug_id: int = 0,
        debug: bool = False,
    ) -> None:
        self.guest_sock = guest_sock
        self.host_sock = host_sock
        if replacements is not None:
            self._masks: tuple[tuple[bytes, bytes], ...] = tuple(replacements)
        elif masks:
            self._masks = tuple(masks)
        elif mask_idle_inhibit:
            self._masks = (IDLE_INHIBIT_MASK,)
        else:
            self._masks = ()
        self._chunk_size = chunk_size
        self._flush_timeout = flush_timeout
        self._debug_id = debug_id
        self._debug = debug
        self._state_lock = threading.Lock()
        self._remaining = 2
        self._closed = False
        self._threads: list[threading.Thread] = []

    def _close_sockets(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
        for sock in (self.guest_sock, self.host_sock):
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    def _run_direction(
        self,
        src: socket.socket,
        dst: socket.socket,
        masks: tuple[tuple[bytes, bytes], ...],
        label: str,
    ) -> None:
        try:
            pump_socket_stream(
                src,
                dst,
                masks=masks,
                chunk_size=self._chunk_size,
                flush_timeout=self._flush_timeout,
                debug_label=label,
                debug=self._debug,
            )
        finally:
            should_close = False
            with self._state_lock:
                self._remaining -= 1
                if self._remaining == 0:
                    should_close = True
            if should_close:
                self._close_sockets()

    def start(self) -> tuple[threading.Thread, threading.Thread]:
        t_g2h = threading.Thread(
            target=self._run_direction,
            args=(self.guest_sock, self.host_sock, (), f"#{self._debug_id} G->H"),
            daemon=True,
        )
        t_h2g = threading.Thread(
            target=self._run_direction,
            args=(self.host_sock, self.guest_sock, self._masks, f"#{self._debug_id} H->G"),
            daemon=True,
        )
        self._threads = [t_g2h, t_h2g]
        t_g2h.start()
        t_h2g.start()
        return t_g2h, t_h2g

    def join(self, timeout: float | None = None) -> None:
        if timeout is None:
            for thread in self._threads:
                thread.join()
        else:
            deadline = time.monotonic() + max(0.0, timeout)
            for thread in self._threads:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self._close_sockets()

    def run(self) -> None:
        self.start()
        self.join()

    def close(self) -> None:
        self._close_sockets()

    def __enter__(self) -> SocketStreamBridge:
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.join()
