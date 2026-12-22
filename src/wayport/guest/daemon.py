# SPDX-License-Identifier: GPL-3.0-or-later
"""Unified guest control daemon (`wayport guest daemon`: VSOCK, --oneshot, --stdio)."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import os
import platform
import signal
import socket
import struct
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from wayport import __version__, get_build_id, resolve_compiled_binary_path
from wayport.constants import (
    IOCTL_VM_SOCKETS_GET_LOCAL_CID,
    VMADDR_CID_ANY,
    VMADDR_CID_HOST,
    VMADDR_CID_LOCAL,
    VSOCK_CONTROL_PORT,
    ConfigError,
    ProtocolError,
)
from wayport.desktop import (
    canonicalize_app_id,
    extract_icon_name,
    find_icon_file,
    list_desktop_apps,
    read_desktop_file,
)
from wayport.protocol import (
    ControlRequest,
    ControlStreamEvent,
    DesktopResponse,
    ErrorEvent,
    ErrorResponse,
    ExitEvent,
    ExportBundleRequest,
    ExportBundleResponse,
    ExportedAppItem,
    ExportedIconData,
    GetDesktopRequest,
    GetIconRequest,
    IconResponse,
    ListAppsRequest,
    ListAppsResponse,
    PingRequest,
    PingResponse,
    RunAppRequest,
    StartedEvent,
    StartTrayRequest,
    StderrEvent,
    StdoutEvent,
    TerminateRequest,
    decode_jsonl,
    encode_jsonl,
)


def log_msg(msg: str) -> None:
    """Writes a prefixed diagnostic line to stderr without ever raising."""
    try:
        sys.stderr.write(f"[WAYPORT-DAEMON] {msg}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def query_local_vsock_cid(vsock_dev: str | Path = "/dev/vsock") -> int | None:
    """Returns the local AF_VSOCK CID from `/dev/vsock`, or None when unavailable."""
    try:
        fd = os.open(str(vsock_dev), os.O_RDONLY)
    except OSError:
        return None
    try:
        buf = bytearray(4)
        try:
            fcntl.ioctl(fd, IOCTL_VM_SOCKETS_GET_LOCAL_CID, buf, True)
        except OSError:
            return None
        cid = int(struct.unpack("<I", bytes(buf))[0])
        if 3 <= cid < VMADDR_CID_ANY:
            return cid
        return None
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def resolve_guest_runtime_dir() -> str:
    """Resolves the guest user runtime directory."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime_dir:
        return runtime_dir
    return f"/run/user/{os.getuid()}"


def self_wayport_cmd() -> list[str]:
    """Returns the command vector used to spawn nested guest `wayport` helpers."""
    if (compiled_bin := resolve_compiled_binary_path()) is not None:
        return [str(compiled_bin)]
    return [sys.executable, "-m", "wayport"]


class _ControlWriter:
    """Thread-safe newline-delimited JSON writer."""

    def __init__(self, writer: BinaryIO) -> None:
        self._writer = writer
        self._lock = threading.Lock()

    def send(self, msg: Any) -> bool:
        data = encode_jsonl(msg)
        with self._lock:
            try:
                self._writer.write(data)
                self._writer.flush()
                return True
            except (OSError, ValueError):
                return False


def _terminate_process_group(
    proc: subprocess.Popen[bytes],
    *,
    term_timeout: float = 2.0,
    kill_timeout: float = 1.0,
) -> None:
    """Terminates a child session with SIGTERM, falling back to SIGKILL."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        with contextlib.suppress(OSError):
            proc.terminate()
    try:
        proc.wait(timeout=term_timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=kill_timeout)


def _stream_pipe(
    pipe: Any,
    emit: Callable[[str], ControlStreamEvent],
    writer: _ControlWriter,
) -> None:
    try:
        while True:
            raw_line = pipe.readline()
            if not raw_line:
                break
            text = (
                raw_line
                if isinstance(raw_line, str)
                else raw_line.decode("utf-8", errors="replace")
            )
            if not writer.send(emit(text)):
                break
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _watch_client_stream(
    watch_reader: BinaryIO,
    proc: subprocess.Popen[bytes],
    stop_event: threading.Event,
) -> None:
    """Watches the incoming control stream for EOF or `TerminateRequest`."""
    with contextlib.suppress(OSError, ValueError):
        while not stop_event.is_set():
            raw = watch_reader.readline()
            if not raw:
                break
            line = raw.strip() if isinstance(raw, bytes) else raw.strip().encode("utf-8")
            if not line:
                continue
            try:
                msg = decode_jsonl(line, ControlRequest)
            except ProtocolError:
                continue
            if isinstance(msg, TerminateRequest):
                break
    if not stop_event.is_set() and proc.poll() is None:
        _terminate_process_group(proc)


def _run_streaming_child(
    proc: subprocess.Popen[bytes],
    out: _ControlWriter,
    *,
    watch_reader: BinaryIO | None,
    include_stdout: bool,
) -> None:
    """Streams child output events until exit and emits `ExitEvent`."""
    stop_event = threading.Event()
    threads: list[threading.Thread] = []
    if include_stdout and proc.stdout is not None:
        t_out = threading.Thread(
            target=_stream_pipe,
            args=(proc.stdout, lambda text: StdoutEvent(data=text), out),
            daemon=True,
        )
        t_out.start()
        threads.append(t_out)
    if proc.stderr is not None:
        t_err = threading.Thread(
            target=_stream_pipe,
            args=(proc.stderr, lambda text: StderrEvent(data=text), out),
            daemon=True,
        )
        t_err.start()
        threads.append(t_err)
    watcher: threading.Thread | None = None
    if watch_reader is not None:
        watcher = threading.Thread(
            target=_watch_client_stream,
            args=(watch_reader, proc, stop_event),
            daemon=True,
        )
        watcher.start()
    raw_rc = proc.wait()
    stop_event.set()
    for thread in threads:
        thread.join(timeout=1.0)
    if watcher is not None:
        watcher.join(timeout=0.2)
    rc = 128 + abs(raw_rc) if raw_rc < 0 else raw_rc
    out.send(ExitEvent(code=rc))


def _handle_export_bundle(req: ExportBundleRequest) -> ExportBundleResponse:
    items: list[ExportedAppItem] = []
    missing: list[str] = []
    for raw_app_id in req.app_ids:
        try:
            canonical = canonicalize_app_id(raw_app_id)
        except (ValueError, ConfigError):
            missing.append(raw_app_id)
            continue
        content = read_desktop_file(canonical)
        if content is None:
            missing.append(raw_app_id)
            continue
        icon_name = extract_icon_name(content)
        icon_data: ExportedIconData | None = None
        if icon_name:
            found = find_icon_file(icon_name)
            if found is not None:
                ext, raw_bytes = found
                icon_data = ExportedIconData(
                    ext=ext,
                    b64=base64.b64encode(raw_bytes).decode("ascii"),
                )
        items.append(
            ExportedAppItem(
                app_id=canonical,
                desktop_content=content,
                icon_name=icon_name,
                icon=icon_data,
            )
        )
    return ExportBundleResponse(ok=True, items=items, missing=missing)


def _build_wrapper_cmd(req: RunAppRequest) -> list[str]:
    args: list[str] = [*self_wayport_cmd(), "guest", "wrapper"]
    if req.vsock_port is not None:
        args.extend(["--vsock-port", str(req.vsock_port)])
    elif req.unix_sock:
        args.extend(["--unix-sock", req.unix_sock])
    args.extend(["--compression", req.compression])
    args.append("--no-gpu" if req.no_gpu else "--gpu")
    if req.expect_tray:
        args.append("--expect-tray")
    args.append("--portal-routing" if req.enable_portal_routing else "--no-portal-routing")
    args.append(
        "--singleton-takeover" if req.enable_singleton_takeover else "--no-singleton-takeover"
    )
    args.append("--vulkan-lvp" if req.vulkan_use_lvp else "--no-vulkan-lvp")
    args.extend(["--guest-locale", req.guest_locale])
    if req.debug:
        args.append("--debug")
    args.append("--")
    args.extend(req.cmd)
    return args


def _validate_run_request(req: RunAppRequest) -> str | None:
    if not req.cmd:
        return "RunAppRequest requires a non-empty cmd"
    if req.vsock_port is not None:
        if not (1 <= req.vsock_port <= 65535):
            return f"Invalid vsock_port {req.vsock_port}; expected 1..65535"
        return None
    if not req.unix_sock:
        return "RunAppRequest requires vsock_port or unix_sock"
    if "\x00" in req.unix_sock:
        return "Invalid unix_sock path"
    return None


def handle_control_request(
    req: ControlRequest,
    writer: BinaryIO | _ControlWriter,
    *,
    watch_reader: BinaryIO | None = None,
    debug: bool = False,
) -> None:
    """Dispatches one decoded control request, writing response/stream frames to `writer`."""
    out = writer if isinstance(writer, _ControlWriter) else _ControlWriter(writer)

    if isinstance(req, PingRequest):
        out.send(
            PingResponse(
                ok=True,
                version=__version__,
                build_id=get_build_id(),
                arch=platform.machine(),
                uid=os.getuid(),
                runtime_dir=resolve_guest_runtime_dir(),
                vsock_cid=query_local_vsock_cid(),
                capabilities=["export_bundle", "run", "start_tray", "vsock_cid"],
            )
        )
        return

    if isinstance(req, ListAppsRequest):
        out.send(ListAppsResponse(ok=True, apps=list_desktop_apps()))
        return

    if isinstance(req, GetDesktopRequest):
        content = read_desktop_file(req.app_id)
        if content is None:
            out.send(ErrorResponse(ok=False, error="Desktop file not found"))
        else:
            out.send(DesktopResponse(ok=True, content=content))
        return

    if isinstance(req, GetIconRequest):
        found = find_icon_file(req.icon_name)
        if found is None:
            out.send(ErrorResponse(ok=False, error="Icon not found"))
        else:
            ext, raw_bytes = found
            out.send(
                IconResponse(
                    ok=True,
                    ext=ext,
                    b64=base64.b64encode(raw_bytes).decode("ascii"),
                )
            )
        return

    if isinstance(req, ExportBundleRequest):
        out.send(_handle_export_bundle(req))
        return

    if isinstance(req, RunAppRequest):
        invalid_reason = _validate_run_request(req)
        if invalid_reason is not None:
            out.send(ErrorEvent(error=invalid_reason))
            return
        child_env: dict[str, str] | None = None
        if req.env:
            child_env = {**os.environ, **req.env}
        try:
            proc = subprocess.Popen(
                _build_wrapper_cmd(req),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                env=child_env,
            )
        except OSError as exc:
            out.send(ErrorEvent(error=f"Failed to spawn guest wrapper: {exc}"))
            return
        if debug:
            log_msg(f"run started pid={proc.pid} cmd={req.cmd[0]!r}")
        out.send(StartedEvent(pid=proc.pid))
        _run_streaming_child(proc, out, watch_reader=watch_reader, include_stdout=True)
        if debug:
            log_msg(f"run exited pid={proc.pid}")
        return

    if isinstance(req, StartTrayRequest):
        if not (1 <= req.vsock_port <= 65535):
            out.send(
                ErrorEvent(error=f"Invalid vsock_port {req.vsock_port}; expected 1..65535")
            )
            return
        tray_cmd = [
            *self_wayport_cmd(),
            "guest",
            "tray-agent",
            "--vsock",
            str(req.vsock_port),
        ]
        if req.debug:
            tray_cmd.append("--debug")
        try:
            proc = subprocess.Popen(
                tray_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            out.send(ErrorEvent(error=f"Failed to spawn guest tray agent: {exc}"))
            return
        if debug:
            log_msg(f"start_tray started pid={proc.pid} vsock_port={req.vsock_port}")
        out.send(StartedEvent(pid=proc.pid))
        _run_streaming_child(proc, out, watch_reader=watch_reader, include_stdout=False)
        if debug:
            log_msg(f"start_tray exited pid={proc.pid}")
        return

    if isinstance(req, TerminateRequest):
        out.send(ErrorResponse(ok=False, error="No active streaming session to terminate"))
        return

    out.send(ErrorResponse(ok=False, error=f"Unsupported control request: {type(req).__name__}"))


def serve_control_stream(
    reader: BinaryIO,
    writer: BinaryIO,
    *,
    oneshot: bool = False,
    debug: bool = False,
) -> int:
    """Serves control requests from `reader`, writing responses to `writer`."""
    out = _ControlWriter(writer)
    while True:
        try:
            raw = reader.readline()
        except (OSError, ValueError):
            return 0
        if not raw:
            break
        line = raw.strip() if isinstance(raw, bytes) else raw.strip().encode("utf-8")
        if not line:
            continue
        try:
            req = decode_jsonl(line, ControlRequest)
        except ProtocolError as exc:
            out.send(ErrorResponse(ok=False, error=str(exc)))
            if oneshot:
                return 1
            continue
        handle_control_request(
            req,
            out,
            watch_reader=reader if oneshot else None,
            debug=debug,
        )
        if oneshot:
            break
    return 0


def _serve_vsock_client(
    conn: socket.socket,
    peer_cid: int | None,
    *,
    debug: bool = False,
) -> None:
    if peer_cid is None or peer_cid not in (VMADDR_CID_HOST, VMADDR_CID_LOCAL):
        log_msg(f"[SECURITY] Rejected unauthorized VSOCK connection from CID {peer_cid}")
        with contextlib.suppress(OSError):
            conn.close()
        return
    reader: Any = None
    writer: Any = None
    try:
        reader = conn.makefile("rb")
        writer = conn.makefile("wb")
        serve_control_stream(reader, writer, oneshot=True, debug=debug)
    except OSError as exc:
        if debug:
            log_msg(f"VSOCK client error: {exc}")
    finally:
        for obj in (reader, writer):
            if obj is not None:
                with contextlib.suppress(OSError):
                    obj.close()
        with contextlib.suppress(OSError):
            conn.close()


def run_guest_daemon(
    *,
    control_port: int = VSOCK_CONTROL_PORT,
    oneshot: bool = False,
    stdio: bool = False,
    debug: bool = False,
) -> int:
    """Runs the guest control daemon in VSOCK listening, `--oneshot`, or `--stdio` mode."""
    if oneshot or stdio:
        return serve_control_stream(
            sys.stdin.buffer,
            sys.stdout.buffer,
            oneshot=oneshot,
            debug=debug,
        )
    if not (1 <= control_port <= 65535):
        log_msg(f"Invalid control port {control_port}; expected 1..65535")
        return 1
    try:
        server = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    except OSError as exc:
        log_msg(f"AF_VSOCK is not supported on this system: {exc}")
        return 1
    try:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((VMADDR_CID_ANY, control_port))
        server.listen(16)
    except OSError as exc:
        log_msg(f"Failed to bind AF_VSOCK (CID ANY, port {control_port}): {exc}")
        with contextlib.suppress(OSError):
            server.close()
        return 1
    log_msg(f"Listening on AF_VSOCK (CID ANY, port {control_port})...")
    stop_event = threading.Event()

    def _handle_stop(_signum: int, _frame: Any) -> None:
        stop_event.set()
        with contextlib.suppress(OSError):
            server.close()

    try:
        signal.signal(signal.SIGTERM, _handle_stop)
        signal.signal(signal.SIGINT, _handle_stop)
    except ValueError:
        pass
    try:
        while not stop_event.is_set():
            try:
                conn, addr = server.accept()
            except OSError:
                break
            peer_cid: int | None = None
            if isinstance(addr, tuple) and addr:
                try:
                    peer_cid = int(addr[0])
                except (TypeError, ValueError):
                    peer_cid = None
            threading.Thread(
                target=_serve_vsock_client,
                args=(conn, peer_cid),
                kwargs={"debug": debug},
                daemon=True,
            ).start()
    finally:
        with contextlib.suppress(OSError):
            server.close()
    return 0
