# SPDX-License-Identifier: GPL-3.0-or-later
"""Event-driven host application runner for all three transport modes."""

from __future__ import annotations

import contextlib
import importlib
import os
import secrets
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from wayport.config import HostPaths, RuntimeConfig, resolve_host_paths
from wayport.constants import VMADDR_CID_ANY, TransportError
from wayport.protocol import (
    ControlStreamEvent,
    ErrorEvent,
    ErrorResponse,
    ExitEvent,
    PingResponse,
    RunAppRequest,
    StderrEvent,
    StdoutEvent,
)
from wayport.stream_bridge import (
    SocketStreamBridge,
    accept_verified_vsock,
    build_protocol_masks,
    detect_host_waypipe_version,
    should_mask_legacy_waypipe_protocols,
)

_ACCEPT_POLL_TIMEOUT_SEC = 0.25
_PROXY_ACCEPT_POLL_TIMEOUT_SEC = 0.25
_WAYPIPE_CLIENT_SOCKET_TIMEOUT_SEC = 3.0
_WAYPIPE_CLIENT_SOCKET_POLL_SEC = 0.01
_CLIENT_EXIT_GRACE_CLEAN_SEC = 2.0
_CLIENT_EXIT_GRACE_ERROR_SEC = 0.5


@runtime_checkable
class StreamingSessionProtocol(Protocol):
    """Minimal streaming session interface returned by `start_app_session()`."""

    pid: int

    def iter_events(self) -> Iterator[ControlStreamEvent | ErrorResponse]: ...

    def terminate(self) -> None: ...

    def close(self) -> None: ...


@runtime_checkable
class RunnerTransportProtocol(Protocol):
    """Transport interface consumed by the host application runner."""

    def ensure_guest_ready(self) -> PingResponse: ...

    def resolve_expected_vsock_cid(self) -> int: ...

    def remote_wayport_command(self) -> list[str]: ...

    def start_app_session(self, req: RunAppRequest) -> StreamingSessionProtocol: ...


class _RunCoordinator:
    """Event-driven wakeup pipe and shared state for the runner's threads and signals."""

    def __init__(self) -> None:
        wake_r, wake_w = os.pipe()
        os.set_blocking(wake_w, False)
        self._wake_r = wake_r
        self._wake_w = wake_w
        self.stop_signal: int | None = None
        self.exit_code: int | None = None
        self.error_seen: bool = False
        self.client_rc: int | None = None
        self.session_finished: bool = False
        self.shutting_down: bool = False

    def wake(self) -> None:
        with contextlib.suppress(OSError):
            os.write(self._wake_w, b"\x01")

    def wait_for_wakeup(self, timeout: float | None = None) -> bool:
        """Waits for a wakeup byte; returns True when woken, False on timeout/error."""
        while True:
            try:
                ready, _, _ = select.select([self._wake_r], [], [], timeout)
            except InterruptedError:
                continue
            except (OSError, ValueError):
                return False
            if not ready:
                return False
            break
        while True:
            try:
                os.read(self._wake_r, 4096)
            except InterruptedError:
                continue
            except OSError:
                break
            try:
                more, _, _ = select.select([self._wake_r], [], [], 0.0)
            except (OSError, ValueError):
                break
            if not more:
                break
        return True

    def close(self) -> None:
        for fd in (self._wake_r, self._wake_w):
            with contextlib.suppress(OSError):
                os.close(fd)


def _normalize_returncode(rc: int) -> int:
    return 128 + abs(rc) if rc < 0 else rc


def _wait_for_remote_completion(coord: _RunCoordinator) -> None:
    """Waits event-driven until a definitive remote outcome or the client-exit grace expires."""
    grace_deadline: float | None = None
    while True:
        if (
            coord.stop_signal is not None
            or coord.exit_code is not None
            or coord.error_seen
            or coord.session_finished
        ):
            return
        client_rc = coord.client_rc
        if client_rc is not None:
            if grace_deadline is None:
                grace = (
                    _CLIENT_EXIT_GRACE_CLEAN_SEC
                    if client_rc == 0
                    else _CLIENT_EXIT_GRACE_ERROR_SEC
                )
                grace_deadline = time.monotonic() + grace
            remaining = grace_deadline - time.monotonic()
            if remaining <= 0:
                return
            coord.wait_for_wakeup(timeout=remaining)
            continue
        if not coord.wait_for_wakeup():
            return


def _safe_write_stream(stream: Any, text: str) -> None:
    if not text:
        return
    try:
        stream.write(text)
        stream.flush()
    except (OSError, ValueError):
        pass


def _terminate_process_group(proc: subprocess.Popen[Any], *, timeout: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=timeout)


def _wait_for_waypipe_client_socket(
    sock_path: Path,
    client_proc: subprocess.Popen[Any],
    timeout: float = _WAYPIPE_CLIENT_SOCKET_TIMEOUT_SEC,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sock_path.exists():
            return
        rc = client_proc.poll()
        if rc is not None:
            raise TransportError(f"Host `waypipe client` exited prematurely with status {rc}.")
        time.sleep(_WAYPIPE_CLIENT_SOCKET_POLL_SEC)
    if sock_path.exists():
        return
    raise TransportError(f"Timed out waiting for host `waypipe client` socket at {sock_path}.")


def _create_vsock_listener(port_min: int, port_max: int) -> tuple[socket.socket, int]:
    if not hasattr(socket, "AF_VSOCK"):
        raise TransportError("AF_VSOCK is not supported on this host platform.")
    last_err: OSError | None = None
    for port in range(port_min, port_max + 1):
        sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(cast(Any, (VMADDR_CID_ANY, port)))
            sock.listen(32)
            return sock, port
        except OSError as exc:
            last_err = exc
            sock.close()
    raise TransportError(
        f"Could not bind any host AF_VSOCK port in {port_min}..{port_max} ({last_err}). "
        "Ensure 'vhost_vsock' is loaded and a Virtio VSOCK device is attached."
    )


def _make_session_dir(runtime_dir: Path) -> Path:
    try:
        runtime_dir.mkdir(parents=True, exist_ok=True)
        session_dir = Path(tempfile.mkdtemp(prefix="wayport-run-", dir=str(runtime_dir)))
        os.chmod(session_dir, 0o700)
    except OSError as exc:
        raise TransportError(
            f"Failed to create private session directory under {runtime_dir}: {exc}"
        ) from exc
    return session_dir


def _spawn_waypipe_client(
    cfg: RuntimeConfig,
    waypipe_bin: str,
    sock_path: Path,
) -> subprocess.Popen[bytes]:
    cmd = [waypipe_bin, "-c", cfg.compression]
    if cfg.no_gpu:
        cmd.append("--no-gpu")
    cmd.extend(["-s", str(sock_path), "client"])
    if cfg.debug:
        print(f"[WAYPORT-DEBUG] Spawning host waypipe client: {cmd!r}", file=sys.stderr)
    try:
        proc = subprocess.Popen(cmd, start_new_session=True)
    except OSError as exc:
        raise TransportError(f"Failed to start host `waypipe client`: {exc}") from exc
    try:
        _wait_for_waypipe_client_socket(sock_path, proc)
    except TransportError:
        _terminate_process_group(proc)
        raise
    return proc


def _start_process_watcher(
    proc: subprocess.Popen[Any],
    coord: _RunCoordinator,
    *,
    is_client: bool,
) -> threading.Thread:
    def watcher() -> None:
        rc = _normalize_returncode(proc.wait())
        if is_client:
            coord.client_rc = rc
        else:
            coord.exit_code = rc
        coord.wake()

    thread = threading.Thread(target=watcher, daemon=True)
    thread.start()
    return thread


def _start_session_reader(
    session: StreamingSessionProtocol,
    coord: _RunCoordinator,
) -> threading.Thread:
    def reader() -> None:
        exit_code: int | None = None
        error_seen = False
        try:
            for event in session.iter_events():
                if isinstance(event, ExitEvent):
                    exit_code = int(event.code)
                    break
                if isinstance(event, StdoutEvent):
                    _safe_write_stream(sys.stdout, event.data)
                elif isinstance(event, StderrEvent):
                    _safe_write_stream(sys.stderr, event.data)
                elif isinstance(event, (ErrorEvent, ErrorResponse)):
                    error_seen = True
                    if event.error:
                        _safe_write_stream(
                            sys.stderr,
                            f"[ERROR] Guest session error: {event.error}\n",
                        )
                    if exit_code is None:
                        exit_code = 1
                    break
        except Exception as exc:
            if not coord.shutting_down:
                error_seen = True
                _safe_write_stream(
                    sys.stderr,
                    f"[WAYPORT-WARN] Remote session event stream failed: {exc}\n",
                )
                if exit_code is None:
                    exit_code = 1
        finally:
            coord.exit_code = exit_code
            coord.error_seen = error_seen
            coord.session_finished = True
            coord.wake()

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    return thread


def _start_bridge_accept_loop(
    listener_sock: socket.socket,
    waypipe_sock_path: Path,
    *,
    expected_cid: int | None,
    masks: tuple[tuple[bytes, bytes], ...],
    stop_event: threading.Event,
    debug: bool = False,
) -> threading.Thread:
    conn_seq = 0

    def loop() -> None:
        nonlocal conn_seq
        while not stop_event.is_set():
            try:
                guest_conn, _addr = accept_verified_vsock(
                    listener_sock,
                    expected_cid=expected_cid,
                    timeout=_ACCEPT_POLL_TIMEOUT_SEC,
                )
            except TransportError:
                if stop_event.is_set():
                    break
                try:
                    if listener_sock.fileno() < 0:
                        break
                except OSError:
                    break
                continue
            except OSError:
                break
            conn_seq += 1
            host_conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                host_conn.connect(str(waypipe_sock_path))
            except OSError as exc:
                print(
                    f"[WAYPORT-WARN] Bridge conn #{conn_seq} failed to connect to host "
                    f"waypipe client socket: {exc}",
                    file=sys.stderr,
                )
                for sock in (guest_conn, host_conn):
                    with contextlib.suppress(OSError):
                        sock.close()
                continue
            if debug:
                print(f"[WAYPORT-DEBUG] Bridge accepted conn #{conn_seq}", file=sys.stderr)
            SocketStreamBridge(
                guest_conn,
                host_conn,
                masks=masks,
                debug_id=conn_seq,
                debug=debug,
            ).start()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def _ensure_tray(
    cfg: RuntimeConfig,
    resolved_paths: HostPaths,
    ensure_tray_fn: Callable[[RuntimeConfig], None] | None,
) -> None:
    if ensure_tray_fn is not None:
        ensure_tray_fn(cfg)
        return
    try:
        systemd_module = importlib.import_module("wayport.host.systemd")
        ensure_fn = systemd_module.ensure_tray_service_running
        ensure_fn(cfg, paths=resolved_paths)
    except Exception as exc:
        print(
            f"[WAYPORT-WARN] Could not auto-start host tray service: {exc}",
            file=sys.stderr,
        )


def _format_remote_prog_token(token: str) -> str:
    """Preserves already-quoted remote program tokens from `quote_remote_guest_path()`."""
    if token.startswith('"$HOME"'):
        return token
    if len(token) >= 2 and token[0] == "'" and token[-1] == "'":
        return token
    return shlex.quote(token)


def _build_ssh_command(
    cfg: RuntimeConfig,
    resolved_paths: HostPaths,
    build_ssh_cmd_fn: Callable[[RuntimeConfig], list[str]] | None,
    *,
    remote_sock: str,
    local_forward_target: str,
    remote_cmd: list[str],
    cmd_tokens: Sequence[str],
) -> list[str]:
    if build_ssh_cmd_fn is not None:
        base_cmd = list(build_ssh_cmd_fn(cfg))
    else:
        try:
            ssh_module = importlib.import_module("wayport.ssh")
        except ImportError as exc:
            raise TransportError(f"SSH support module unavailable: {exc}") from exc
        builder = ssh_module.build_ssh_base_cmd
        base_cmd = list(builder(cfg, paths=resolved_paths, use_control_master=True))
    if not base_cmd:
        raise TransportError("SSH command builder returned an empty command.")
    wrapper_flags: list[str] = [
        "--compression",
        cfg.compression,
        "--no-gpu" if cfg.no_gpu else "--gpu",
    ]
    if cfg.auto_start_tray:
        wrapper_flags.append("--expect-tray")
    wrapper_flags.append(
        "--portal-routing" if cfg.enable_portal_routing else "--no-portal-routing"
    )
    wrapper_flags.append(
        "--singleton-takeover"
        if cfg.enable_singleton_takeover
        else "--no-singleton-takeover"
    )
    wrapper_flags.append("--vulkan-lvp" if cfg.vulkan_use_lvp else "--no-vulkan-lvp")
    wrapper_flags.extend(["--guest-locale", cfg.guest_locale])
    if cfg.debug:
        wrapper_flags.append("--debug")
    tail_tokens = [
        "guest",
        "wrapper",
        "--unix-sock",
        remote_sock,
        *wrapper_flags,
        "--",
        *cmd_tokens,
    ]
    remote_command = " ".join(
        [
            *(_format_remote_prog_token(tok) for tok in remote_cmd),
            *(shlex.quote(tok) for tok in tail_tokens),
        ]
    )
    ssh_options = [
        "-o",
        "ExitOnForwardFailure=yes",
        "-R",
        f"{remote_sock}:{local_forward_target}",
    ]
    return [*base_cmd[:-1], *ssh_options, base_cmd[-1], remote_command]


def _start_ssh_proxy_loop(
    proxy_listener: socket.socket,
    waypipe_sock_path: Path,
    *,
    masks: tuple[tuple[bytes, bytes], ...],
    stop_event: threading.Event,
    debug: bool = False,
) -> threading.Thread:
    def loop() -> None:
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select(
                    [proxy_listener],
                    [],
                    [],
                    _PROXY_ACCEPT_POLL_TIMEOUT_SEC,
                )
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                incoming, _addr = proxy_listener.accept()
            except OSError:
                break
            host_conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                host_conn.connect(str(waypipe_sock_path))
            except OSError as exc:
                print(
                    f"[WAYPORT-WARN] SSH proxy failed to connect to local waypipe socket: {exc}",
                    file=sys.stderr,
                )
                for sock in (incoming, host_conn):
                    with contextlib.suppress(OSError):
                        sock.close()
                continue
            SocketStreamBridge(
                incoming,
                host_conn,
                masks=masks,
                debug=debug,
            ).start()

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    return thread


def run_guest_application(
    cfg: RuntimeConfig,
    cmd_tokens: Sequence[str],
    *,
    transport: RunnerTransportProtocol | None = None,
    ensure_tray_fn: Callable[[RuntimeConfig], None] | None = None,
    build_ssh_cmd_fn: Callable[[RuntimeConfig], list[str]] | None = None,
    waypipe_bin: str = "waypipe",
    paths: HostPaths | None = None,
) -> int:
    """Launches a guest GUI application using the configured transport mode."""
    if not cmd_tokens:
        raise TransportError("No guest command specified for 'run'.")
    resolved_paths = paths if paths is not None else resolve_host_paths()
    if transport is None:
        try:
            transport_module = importlib.import_module("wayport.transport.base")
        except ImportError as exc:
            raise TransportError(f"Transport backend unavailable: {exc}") from exc
        factory = transport_module.create_control_transport
        transport = cast(RunnerTransportProtocol, factory(cfg, paths=resolved_paths))
    if cfg.auto_start_tray:
        _ensure_tray(cfg, resolved_paths, ensure_tray_fn)

    session_dir: Path | None = None
    waypipe_sock_path: Path | None = None
    proxy_listener: socket.socket | None = None
    listener_sock: socket.socket | None = None
    waypipe_proc: subprocess.Popen[bytes] | None = None
    ssh_proc: subprocess.Popen[bytes] | None = None
    session: StreamingSessionProtocol | None = None
    accept_thread: threading.Thread | None = None
    background_threads: list[threading.Thread] = []
    coord = _RunCoordinator()
    stop_event = threading.Event()
    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)

    def handle_signal(signum: int, _frame: object) -> None:
        if coord.stop_signal is None:
            coord.stop_signal = signum
        coord.wake()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        session_dir = _make_session_dir(resolved_paths.runtime_dir)
        waypipe_sock_path = session_dir / "waypipe-client.sock"
        waypipe_proc = _spawn_waypipe_client(cfg, waypipe_bin, waypipe_sock_path)
        background_threads.append(
            _start_process_watcher(waypipe_proc, coord, is_client=True)
        )
        host_waypipe_version = (
            detect_host_waypipe_version(waypipe_bin)
            if cfg.effective_mask_legacy_protocols
            else None
        )
        legacy_masks_active = should_mask_legacy_waypipe_protocols(
            enabled=cfg.effective_mask_legacy_protocols,
            host_waypipe_version=host_waypipe_version,
        )
        masks = build_protocol_masks(
            mask_idle_inhibit=cfg.effective_mask_idle_inhibit,
            mask_legacy_protocols=legacy_masks_active,
        )
        if cfg.debug:
            print(
                f"[WAYPORT-DEBUG] host_waypipe_version={host_waypipe_version!r} "
                f"active_masks={len(masks)}",
                file=sys.stderr,
            )
        if cfg.mode in ("vsock", "hybrid"):
            expected_cid = transport.resolve_expected_vsock_cid()
            listener_sock, vsock_port = _create_vsock_listener(
                cfg.app_port_min,
                cfg.app_port_max,
            )
            if cfg.debug:
                print(
                    f"[WAYPORT-DEBUG] Listening on host AF_VSOCK port {vsock_port} "
                    f"-> {waypipe_sock_path}",
                    file=sys.stderr,
                )
            accept_thread = _start_bridge_accept_loop(
                listener_sock,
                waypipe_sock_path,
                expected_cid=expected_cid,
                masks=masks,
                stop_event=stop_event,
                debug=cfg.debug,
            )
            req = RunAppRequest(
                cmd=list(cmd_tokens),
                vsock_port=vsock_port,
                compression=cfg.compression,
                no_gpu=cfg.no_gpu,
                expect_tray=cfg.auto_start_tray,
                enable_portal_routing=cfg.enable_portal_routing,
                enable_singleton_takeover=cfg.enable_singleton_takeover,
                vulkan_use_lvp=cfg.vulkan_use_lvp,
                guest_locale=cfg.guest_locale,
                debug=cfg.debug,
            )
            session = transport.start_app_session(req)
            background_threads.append(_start_session_reader(session, coord))
        else:
            ping = transport.ensure_guest_ready()
            remote_cmd = list(transport.remote_wayport_command())
            remote_rt = (ping.runtime_dir or "").rstrip("/") or "/tmp"
            token = secrets.token_hex(4)
            remote_sock = f"{remote_rt}/wayport-ssh-{token}.sock"
            local_forward_target: Path = waypipe_sock_path
            if masks:
                proxy_sock_path = session_dir / "proxy.sock"
                proxy_listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                proxy_listener.bind(str(proxy_sock_path))
                os.chmod(proxy_sock_path, 0o600)
                proxy_listener.listen(8)
                local_forward_target = proxy_sock_path
                background_threads.append(
                    _start_ssh_proxy_loop(
                        proxy_listener,
                        waypipe_sock_path,
                        masks=masks,
                        stop_event=stop_event,
                        debug=cfg.debug,
                    )
                )
            ssh_cmd = _build_ssh_command(
                cfg,
                resolved_paths,
                build_ssh_cmd_fn,
                remote_sock=remote_sock,
                local_forward_target=str(local_forward_target),
                remote_cmd=remote_cmd,
                cmd_tokens=cmd_tokens,
            )
            if cfg.debug:
                print(f"[WAYPORT-DEBUG] Spawning SSH session: {ssh_cmd!r}", file=sys.stderr)
            ssh_proc = subprocess.Popen(ssh_cmd, stdin=subprocess.DEVNULL, start_new_session=True)
            background_threads.append(
                _start_process_watcher(ssh_proc, coord, is_client=False)
            )

        _wait_for_remote_completion(coord)
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        coord.shutting_down = True
        stop_event.set()
        if listener_sock is not None:
            with contextlib.suppress(OSError):
                listener_sock.close()
        if proxy_listener is not None:
            with contextlib.suppress(OSError):
                proxy_listener.close()
        if session is not None:
            with contextlib.suppress(Exception):
                session.terminate()
            with contextlib.suppress(Exception):
                session.close()
        if ssh_proc is not None:
            _terminate_process_group(ssh_proc)
        if waypipe_proc is not None:
            _terminate_process_group(waypipe_proc)
        for thread in background_threads:
            thread.join(timeout=1.0)
        if accept_thread is not None:
            accept_thread.join(timeout=1.0)
        if session_dir is not None:
            shutil.rmtree(session_dir, ignore_errors=True)
        coord.close()

    if coord.stop_signal is not None:
        return 128 + coord.stop_signal
    if coord.exit_code is not None:
        return coord.exit_code
    if coord.error_seen:
        return 1
    if coord.client_rc not in (None, 0):
        return int(coord.client_rc)
    return 0
