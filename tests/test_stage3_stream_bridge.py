# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for verified AF_VSOCK accept and header-aware SocketStreamBridge masking."""

from __future__ import annotations

import contextlib
import os
import socket
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from wayport.constants import (
    IDLE_INHIBIT_MASK,
    LEGACY_WAYPIPE_PROTOCOL_MASKS,
    TransportError,
)
from wayport.stream_bridge import (
    SocketStreamBridge,
    accept_verified_vsock,
    build_protocol_masks,
    clear_waypipe_version_cache,
    detect_host_waypipe_version,
    pump_socket_stream,
    should_mask_legacy_waypipe_protocols,
)


class _FakeVsockListener:
    def __init__(
        self,
        responses: Sequence[tuple[socket.socket, Any] | BaseException],
    ) -> None:
        self._responses = list(responses)
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)

    def accept(self) -> tuple[socket.socket, Any]:
        if not self._responses:
            raise TimeoutError("no queued connections")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _ChunkedReader:
    def __init__(self, chunks: Sequence[bytes]) -> None:
        self._chunks = list(chunks)

    def recv(self, _size: int) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class _CollectingWriter:
    def __init__(self) -> None:
        self.data = bytearray()
        self.shutdown_called = False

    def send(self, data: Any, flags: int = 0) -> int:
        self.data.extend(data)
        return len(data)

    def shutdown(self, _how: int) -> None:
        self.shutdown_called = True


def _byte_chunks(payload: bytes) -> list[bytes]:
    return [payload[i : i + 1] for i in range(len(payload))]


def _recv_until_eof(sock: socket.socket) -> bytes:
    chunks: list[bytes] = []
    while True:
        data = sock.recv(65536)
        if not data:
            break
        chunks.append(data)
    return b"".join(chunks)


def _write_fake_waypipe(
    tmp_path: Path,
    name: str,
    output: str,
    *,
    exit_code: int = 0,
) -> Path:
    script = tmp_path / name
    script.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        f"print({output!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


@pytest.fixture(autouse=True)
def _clear_waypipe_version_cache():
    clear_waypipe_version_cache()
    yield
    clear_waypipe_version_cache()


# ------------------------------------------------------------------------------
# T6.2: Host waypipe version detection & legacy mask gating
# ------------------------------------------------------------------------------


def test_detect_host_waypipe_version_parses_and_caches(tmp_path, monkeypatch):
    counter = tmp_path / "versions-count.txt"
    script = tmp_path / "fake-waypipe"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib\n"
        f"p = pathlib.Path({str(counter)!r})\n"
        "count = int(p.read_text(encoding='utf-8')) if p.exists() else 0\n"
        "p.write_text(str(count + 1), encoding='utf-8')\n"
        "print(os.environ.get('FAKE_VERSION', 'waypipe 0.11.2'))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("FAKE_VERSION", "waypipe 0.11.2")
    assert detect_host_waypipe_version(str(script)) == (0, 11, 2)
    monkeypatch.setenv("FAKE_VERSION", "waypipe 0.8.6")
    assert detect_host_waypipe_version(str(script)) == (0, 11, 2)
    assert counter.read_text(encoding="utf-8") == "1"
    assert detect_host_waypipe_version(str(script), use_cache=False) == (0, 8, 6)
    assert counter.read_text(encoding="utf-8") == "2"
    clear_waypipe_version_cache()
    assert detect_host_waypipe_version(str(script)) == (0, 8, 6)
    assert counter.read_text(encoding="utf-8") == "3"


def test_detect_host_waypipe_version_resolves_bare_binary_from_path(
    tmp_path,
    monkeypatch,
):
    _write_fake_waypipe(tmp_path, "waypipe", "waypipe 0.11.2")
    monkeypatch.setenv(
        "PATH",
        f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
    )
    assert detect_host_waypipe_version("waypipe") == (0, 11, 2)


def test_detect_host_waypipe_version_missing_unparseable_and_versions(tmp_path):
    assert detect_host_waypipe_version(str(tmp_path / "missing-waypipe")) is None
    assert (
        detect_host_waypipe_version(
            "wayport-definitely-missing-waypipe-binary",
            use_cache=False,
        )
        is None
    )
    unparseable = _write_fake_waypipe(tmp_path, "bad-waypipe", "no version info here")
    assert detect_host_waypipe_version(str(unparseable)) is None
    legacy = _write_fake_waypipe(tmp_path, "legacy-waypipe", "waypipe 0.8.6")
    assert detect_host_waypipe_version(str(legacy)) == (0, 8, 6)
    modern = _write_fake_waypipe(tmp_path, "modern-waypipe", "waypipe 0.11.2")
    assert detect_host_waypipe_version(str(modern)) == (0, 11, 2)


def test_should_mask_legacy_waypipe_protocols_gating():
    assert (
        should_mask_legacy_waypipe_protocols(
            enabled=True,
            host_waypipe_version=(0, 8, 6),
        )
        is True
    )
    assert (
        should_mask_legacy_waypipe_protocols(
            enabled=True,
            host_waypipe_version=(0, 9, 9),
        )
        is True
    )
    assert (
        should_mask_legacy_waypipe_protocols(
            enabled=False,
            host_waypipe_version=(0, 8, 6),
        )
        is False
    )
    assert (
        should_mask_legacy_waypipe_protocols(
            enabled=True,
            host_waypipe_version=(0, 10, 0),
        )
        is False
    )
    assert (
        should_mask_legacy_waypipe_protocols(
            enabled=True,
            host_waypipe_version=(0, 11, 2),
        )
        is False
    )
    assert (
        should_mask_legacy_waypipe_protocols(
            enabled=True,
            host_waypipe_version=None,
        )
        is False
    )


# ------------------------------------------------------------------------------
# T3.4: accept_verified_vsock (SEC-1)
# ------------------------------------------------------------------------------


def test_accept_verified_vsock_rejects_rogue_cid_and_returns_good_connection(capsys):
    rogue_local, rogue_peer = socket.socketpair()
    good_local, good_peer = socket.socketpair()
    listener = _FakeVsockListener(
        [(rogue_local, (99, 1234)), (good_local, (3, 1235))]
    )
    try:
        conn, addr = accept_verified_vsock(listener, expected_cid=3, timeout=2.0)
        assert conn is good_local
        assert addr == (3, 1235)
        assert rogue_local.fileno() == -1
        assert good_local.fileno() != -1
        captured = capsys.readouterr()
        assert (
            "[SECURITY] Rejected AF_VSOCK connection from unexpected peer CID 99 "
            "(expected 3)"
        ) in captured.err
    finally:
        for sock in (conn, good_peer, rogue_peer):
            with contextlib.suppress(OSError):
                sock.close()


def test_accept_verified_vsock_times_out_when_only_rogue_cids_connect(capsys):
    rogue_local, rogue_peer = socket.socketpair()
    listener = _FakeVsockListener([(rogue_local, (99, 1234))])
    try:
        with pytest.raises(
            TransportError,
            match="Timed out waiting for verified guest VSOCK connection",
        ):
            accept_verified_vsock(listener, expected_cid=3, timeout=1.0)
        assert rogue_local.fileno() == -1
        captured = capsys.readouterr()
        assert "unexpected peer CID 99 (expected 3)" in captured.err
    finally:
        rogue_peer.close()


def test_accept_verified_vsock_skips_cid_check_for_non_tuple_addr():
    local, peer = socket.socketpair()
    listener = _FakeVsockListener([(local, "")])
    try:
        conn, addr = accept_verified_vsock(listener, expected_cid=3, timeout=1.0)
        assert conn is local
        assert addr == ""
        assert local.fileno() != -1
    finally:
        conn.close()
        peer.close()


def test_accept_verified_vsock_allows_any_peer_when_expected_cid_is_none(capsys):
    local, peer = socket.socketpair()
    listener = _FakeVsockListener([(local, (99, 1234))])
    try:
        conn, addr = accept_verified_vsock(listener, expected_cid=None, timeout=1.0)
        assert conn is local
        assert addr == (99, 1234)
        assert capsys.readouterr().err == ""
    finally:
        conn.close()
        peer.close()


# ------------------------------------------------------------------------------
# T3.4: pump_socket_stream masking across boundaries (BUG-7, PERF-3)
# ------------------------------------------------------------------------------


def test_build_protocol_masks_combinations():
    assert build_protocol_masks(
        mask_idle_inhibit=False, mask_legacy_protocols=False
    ) == ()
    assert build_protocol_masks(
        mask_idle_inhibit=True, mask_legacy_protocols=False
    ) == (IDLE_INHIBIT_MASK,)
    combined = build_protocol_masks(
        mask_idle_inhibit=True, mask_legacy_protocols=True
    )
    assert combined[0] == IDLE_INHIBIT_MASK
    assert combined[1:] == LEGACY_WAYPIPE_PROTOCOL_MASKS


def test_pump_masks_every_single_byte_boundary_and_leaves_unframed_text_untouched():
    all_masks = build_protocol_masks(
        mask_idle_inhibit=True, mask_legacy_protocols=True
    )
    framed = b"HEAD" + IDLE_INHIBIT_MASK[0] + b"MID"
    for needle, _replacement in LEGACY_WAYPIPE_PROTOCOL_MASKS:
        framed += b"X" + needle
    framed += b"TAIL"
    expected = b"HEAD" + IDLE_INHIBIT_MASK[1] + b"MID"
    for _needle, replacement in LEGACY_WAYPIPE_PROTOCOL_MASKS:
        expected += b"X" + replacement
    expected += b"TAIL"

    writer = _CollectingWriter()
    pump_socket_stream(
        _ChunkedReader(_byte_chunks(framed)),
        writer,
        masks=all_masks,
    )
    assert bytes(writer.data) == expected
    assert writer.shutdown_called

    unframed = (
        b"clipboard: zwp_idle_inhibit_manager_v1 ext_data_control_manager_v1 "
        b"wp_color_manager_v1 xdg_toplevel_icon_manager_v1 wl_fixes"
    )
    writer_unframed = _CollectingWriter()
    pump_socket_stream(
        _ChunkedReader(_byte_chunks(unframed)),
        writer_unframed,
        masks=all_masks,
    )
    assert bytes(writer_unframed.data) == unframed


def test_pump_accepts_legacy_mask_idle_inhibit_keyword():
    writer = _CollectingWriter()
    pump_socket_stream(
        _ChunkedReader([IDLE_INHIBIT_MASK[0]]),
        writer,
        mask_idle_inhibit=True,
    )
    assert bytes(writer.data) == IDLE_INHIBIT_MASK[1]


def test_pump_flushes_trailing_partial_needle_prefix_on_eof():
    partial = IDLE_INHIBIT_MASK[0][:12]
    payload = b"prefix" + partial
    writer = _CollectingWriter()
    pump_socket_stream(
        _ChunkedReader(_byte_chunks(payload)),
        writer,
        masks=(IDLE_INHIBIT_MASK,),
        flush_timeout=0.01,
    )
    assert bytes(writer.data) == payload


def test_pump_bulk_non_matching_transfer_has_zero_holdback_delay():
    masks = build_protocol_masks(
        mask_idle_inhibit=True, mask_legacy_protocols=True
    )
    sender, receiver = socket.socketpair()
    chunk = b"A" * 65536
    total_chunks = 64

    def send_all() -> None:
        for _ in range(total_chunks):
            sender.sendall(chunk)
        sender.shutdown(socket.SHUT_WR)

    thread = threading.Thread(target=send_all)
    thread.start()
    writer = _CollectingWriter()
    started = time.monotonic()
    pump_socket_stream(receiver, writer, masks=masks)
    elapsed = time.monotonic() - started
    thread.join(timeout=5.0)
    receiver.close()
    sender.close()
    assert len(writer.data) == len(chunk) * total_chunks
    assert elapsed < 0.1


def test_pump_drains_already_queued_split_needle_without_sleeping():
    sender, receiver = socket.socketpair()
    needle, replacement = IDLE_INHIBIT_MASK
    sender.sendall(needle[:10])
    sender.sendall(needle[10:] + b"Y")
    sender.shutdown(socket.SHUT_WR)
    writer = _CollectingWriter()
    started = time.monotonic()
    pump_socket_stream(
        receiver,
        writer,
        masks=(IDLE_INHIBIT_MASK,),
        chunk_size=10,
        flush_timeout=0.2,
    )
    elapsed = time.monotonic() - started
    sender.close()
    receiver.close()
    assert bytes(writer.data) == replacement + b"Y"
    assert elapsed < 0.1


# ------------------------------------------------------------------------------
# T3.4: SocketStreamBridge masking and deterministic fd closure
# ------------------------------------------------------------------------------


def test_socket_stream_bridge_masks_host_to_guest_and_closes_both_fds():
    guest_client, guest_bridge = socket.socketpair()
    host_bridge, host_client = socket.socketpair()
    guest_client.settimeout(3.0)
    host_client.settimeout(3.0)
    bridge = SocketStreamBridge(guest_bridge, host_bridge, masks=(IDLE_INHIBIT_MASK,))
    try:
        t_g2h, t_h2g = bridge.start()
        host_client.sendall(b"PRE" + IDLE_INHIBIT_MASK[0] + b"POST")
        host_client.shutdown(socket.SHUT_WR)
        guest_client.sendall(b"guest-payload")
        guest_client.shutdown(socket.SHUT_WR)
        guest_received = _recv_until_eof(guest_client)
        host_received = _recv_until_eof(host_client)
        t_g2h.join(timeout=3.0)
        t_h2g.join(timeout=3.0)
        assert not t_g2h.is_alive()
        assert not t_h2g.is_alive()
        assert guest_received == b"PRE" + IDLE_INHIBIT_MASK[1] + b"POST"
        assert host_received == b"guest-payload"
        assert guest_bridge.fileno() == -1
        assert host_bridge.fileno() == -1
    finally:
        bridge.close()
        guest_client.close()
        host_client.close()
