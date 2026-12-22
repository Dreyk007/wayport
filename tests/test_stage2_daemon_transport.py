# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 2 guest daemon, VSOCK transport, and SSH transport tests."""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import io
import json
import os
import platform
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

import wayport
from wayport import get_build_id
from wayport.config import HostPaths, RuntimeConfig, build_runtime_config, resolve_host_paths
from wayport.constants import IOCTL_VM_SOCKETS_GET_LOCAL_CID, VMADDR_CID_ANY, TransportError
from wayport.desktop import find_icon_file, list_desktop_apps, read_desktop_file
from wayport.guest import daemon
from wayport.protocol import (
    AppEntry,
    ControlRequest,
    DesktopResponse,
    ErrorEvent,
    ErrorResponse,
    ExitEvent,
    ExportBundleRequest,
    ExportBundleResponse,
    ExportedAppItem,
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
from wayport.ssh import (
    build_ssh_base_cmd,
    control_master_socket_path,
    quote_remote_guest_path,
)
from wayport.transport import ssh_transport
from wayport.transport.ssh_transport import SSHControlTransport, SSHStreamingSession
from wayport.transport.vsock_transport import VsockControlTransport, VsockStreamingSession


def _cfg(tmp_path: Path, **kwargs: object) -> RuntimeConfig:
    mode = str(kwargs.get("mode", "hybrid"))
    default_require = bool(kwargs.get("vm_target")) or mode in ("hybrid", "ssh")
    require_target = bool(kwargs.pop("require_target", default_require))
    env = {"HOME": str(tmp_path / "home")}
    return build_runtime_config(env=env, require_target=require_target, **kwargs)  # type: ignore[arg-type]


def _paths(tmp_path: Path, runtime: Path | None = None) -> HostPaths:
    home = tmp_path / "host-home"
    runtime_dir = runtime if runtime is not None else tmp_path / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    return resolve_host_paths(
        env={"HOME": str(home), "XDG_RUNTIME_DIR": str(runtime_dir)},
        home=home,
        uid=1000,
    )


@pytest.fixture
def short_runtime() -> Iterator[Path]:
    runtime = Path(tempfile.mkdtemp(prefix="wprt-"))
    try:
        yield runtime
    finally:
        shutil.rmtree(runtime, ignore_errors=True)


def _close_quietly(*objs: object) -> None:
    for obj in objs:
        close = getattr(obj, "close", None)
        if close is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            close()


@pytest.fixture
def guest_apps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    apps_dir = tmp_path / "guest-apps"
    icons_dir = tmp_path / "guest-icons"
    apps_dir.mkdir()
    icons_dir.mkdir()
    (apps_dir / "demo.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Demo App\nExec=/usr/bin/demo\nIcon=demo-icon\n",
        encoding="utf-8",
    )
    (apps_dir / "other.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Other App\nExec=/usr/bin/other\n"
        "Icon=missing-icon\n",
        encoding="utf-8",
    )
    (icons_dir / "demo-icon.svg").write_bytes(b"<svg>demo</svg>")
    monkeypatch.setattr(daemon, "list_desktop_apps", lambda: list_desktop_apps([apps_dir]))
    monkeypatch.setattr(
        daemon,
        "read_desktop_file",
        lambda app_id: read_desktop_file(app_id, [apps_dir]),
    )
    monkeypatch.setattr(
        daemon,
        "find_icon_file",
        lambda icon_name: find_icon_file(icon_name, [icons_dir]),
    )
    return apps_dir, icons_dir


def _oneshot(req: ControlRequest) -> list[dict[str, object]]:
    reader = io.BytesIO(encode_jsonl(req))
    writer = io.BytesIO()
    rc = daemon.serve_control_stream(reader, writer, oneshot=True)
    assert rc == 0
    return [json.loads(line) for line in writer.getvalue().splitlines() if line.strip()]


def _write_fake_wrapper(tmp_path: Path) -> Path:
    path = tmp_path / "fake_wrapper.py"
    path.write_text(
        "import signal, sys, time\n"
        "args = sys.argv[1:]\n"
        "sep = args.index('--') if '--' in args else len(args)\n"
        "wrapper_args = args[:sep]\n"
        "cmd_args = args[sep + 1:] if sep < len(args) else []\n"
        "print('WRAPPER_ARGS:' + ' '.join(wrapper_args), flush=True)\n"
        "print('CMD:' + ' '.join(cmd_args), flush=True)\n"
        "sys.stderr.write('ERR:' + ' '.join(cmd_args) + '\\n')\n"
        "sys.stderr.flush()\n"
        "if cmd_args and cmd_args[0] == 'sleep':\n"
        "    time.sleep(float(cmd_args[1]) if len(cmd_args) > 1 else 30.0)\n"
        "if cmd_args and cmd_args[0] == 'ignoreterm':\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    print('READY', flush=True)\n"
        "    time.sleep(30.0)\n"
        "sys.exit(7 if (cmd_args and cmd_args[0] == 'exit7') else 0)\n",
        encoding="utf-8",
    )
    return path


def _serving_connect_fn():
    def connect_fn() -> socket.socket:
        client, server = socket.socketpair()

        def serve() -> None:
            reader = server.makefile("rb")
            writer = server.makefile("wb")
            try:
                daemon.serve_control_stream(reader, writer, oneshot=True)
            finally:
                reader.close()
                writer.close()
                server.close()

        threading.Thread(target=serve, daemon=True).start()
        return client

    return connect_fn


# ------------------------------------------------------------------------------
# 1. guest.daemon
# ------------------------------------------------------------------------------


def test_daemon_ping_oneshot_bytesio(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon, "query_local_vsock_cid", lambda *_a, **_k: 7)
    frames = _oneshot(PingRequest())
    assert len(frames) == 1
    frame = frames[0]
    assert frame["ok"] is True
    assert frame["version"] == wayport.__version__
    assert frame["build_id"] == get_build_id()
    assert frame["arch"] == platform.machine()
    assert frame["uid"] == os.getuid()
    assert frame["vsock_cid"] == 7
    assert set(frame["capabilities"]) >= {"export_bundle", "run", "start_tray", "vsock_cid"}


def test_daemon_list_apps_desktop_and_icon(guest_apps: tuple[Path, Path]) -> None:
    listed = _oneshot(ListAppsRequest())[0]
    assert listed["ok"] is True
    assert listed["apps"] == [
        {"id": "demo", "name": "Demo App"},
        {"id": "other", "name": "Other App"},
    ]

    desk = _oneshot(GetDesktopRequest(app_id="demo"))[0]
    assert desk["ok"] is True
    assert "Name=Demo App" in str(desk["content"])

    missing_desk = _oneshot(GetDesktopRequest(app_id="missing"))[0]
    assert missing_desk == {"ok": False, "error": "Desktop file not found"}

    icon = _oneshot(GetIconRequest(icon_name="demo-icon"))[0]
    assert icon == {
        "ok": True,
        "ext": ".svg",
        "b64": base64.b64encode(b"<svg>demo</svg>").decode("ascii"),
    }

    missing_icon = _oneshot(GetIconRequest(icon_name="missing-icon"))[0]
    assert missing_icon == {"ok": False, "error": "Icon not found"}


def test_daemon_export_bundle_single_batch(guest_apps: tuple[Path, Path]) -> None:
    resp = _oneshot(ExportBundleRequest(app_ids=["demo.desktop", "other", "ghost"]))[0]
    assert resp["ok"] is True
    assert resp["missing"] == ["ghost"]
    items = {item["app_id"]: item for item in resp["items"]}
    assert set(items) == {"demo", "other"}
    demo = items["demo"]
    assert "Name=Demo App" in demo["desktop_content"]
    assert demo["icon_name"] == "demo-icon"
    assert demo["icon"]["ext"] == ".svg"
    assert base64.b64decode(demo["icon"]["b64"]) == b"<svg>demo</svg>"
    other = items["other"]
    assert other["icon_name"] == "missing-icon"
    assert other["icon"] is None


def test_daemon_stdio_serves_sequential_requests(guest_apps: tuple[Path, Path]) -> None:
    reader = io.BytesIO(encode_jsonl(PingRequest()) + encode_jsonl(ListAppsRequest()))
    writer = io.BytesIO()
    rc = daemon.serve_control_stream(reader, writer, oneshot=False)
    assert rc == 0
    frames = [json.loads(line) for line in writer.getvalue().splitlines() if line.strip()]
    assert len(frames) == 2
    assert frames[0]["ok"] is True
    assert frames[1]["apps"][0]["id"] == "demo"


def test_daemon_malformed_request_returns_error() -> None:
    reader = io.BytesIO(b'{"op": "nope"}\n')
    writer = io.BytesIO()
    rc = daemon.serve_control_stream(reader, writer, oneshot=True)
    assert rc == 1
    frame = json.loads(writer.getvalue().splitlines()[0])
    assert frame["ok"] is False
    assert frame["error"]


def test_daemon_rejects_invalid_run_and_tray_requests() -> None:
    cases = [
        RunAppRequest(cmd=[], vsock_port=5100),
        RunAppRequest(cmd=["app"]),
        RunAppRequest(cmd=["app"], vsock_port=0),
        RunAppRequest(cmd=["app"], vsock_port=70000),
        StartTrayRequest(vsock_port=0),
        StartTrayRequest(vsock_port=70000),
    ]
    for req in cases:
        frames = _oneshot(req)
        assert frames[0]["event"] == "error"
        assert frames[0]["ok"] is False


def test_daemon_run_streaming_events_over_socketpair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wrapper = _write_fake_wrapper(tmp_path)
    monkeypatch.setattr(daemon, "self_wayport_cmd", lambda: [sys.executable, str(fake_wrapper)])

    c_sock, s_sock = socket.socketpair()
    req = RunAppRequest(
        cmd=["exit7"],
        vsock_port=5100,
        compression="lz4",
        no_gpu=False,
        expect_tray=True,
    )
    c_sock.sendall(encode_jsonl(req))
    s_reader = s_sock.makefile("rb")
    s_writer = s_sock.makefile("wb")
    done = threading.Event()

    def serve() -> None:
        try:
            daemon.serve_control_stream(s_reader, s_writer, oneshot=True)
        finally:
            done.set()

    threading.Thread(target=serve, daemon=True).start()
    client_reader = c_sock.makefile("rb")
    events: list[dict[str, object]] = []
    while True:
        raw = client_reader.readline()
        assert raw
        frame = json.loads(raw)
        events.append(frame)
        if frame.get("event") in ("exit", "error"):
            break

    assert done.wait(timeout=5.0)
    assert events[0]["event"] == "started"
    assert int(events[0]["pid"]) > 0  # type: ignore[arg-type]
    stdout_text = "".join(
        str(ev["data"]) for ev in events if ev.get("event") == "stdout"
    )
    stderr_text = "".join(
        str(ev["data"]) for ev in events if ev.get("event") == "stderr"
    )
    assert "WRAPPER_ARGS:guest wrapper --vsock-port 5100 --compression lz4 --gpu" in stdout_text
    assert "--expect-tray --portal-routing --singleton-takeover --vulkan-lvp" in stdout_text
    assert "--guest-locale C.UTF-8" in stdout_text
    assert "CMD:exit7" in stdout_text
    assert "ERR:exit7" in stderr_text
    assert events[-1]["event"] == "exit"
    assert events[-1]["code"] == 7

    _close_quietly(client_reader, c_sock, s_reader, s_writer, s_sock)


def test_daemon_run_terminate_request_kills_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wrapper = _write_fake_wrapper(tmp_path)
    monkeypatch.setattr(daemon, "self_wayport_cmd", lambda: [sys.executable, str(fake_wrapper)])

    c_sock, s_sock = socket.socketpair()
    c_sock.sendall(encode_jsonl(RunAppRequest(cmd=["sleep", "30"], vsock_port=5100)))
    s_reader = s_sock.makefile("rb")
    s_writer = s_sock.makefile("wb")
    done = threading.Event()

    def serve() -> None:
        try:
            daemon.serve_control_stream(s_reader, s_writer, oneshot=True)
        finally:
            done.set()

    threading.Thread(target=serve, daemon=True).start()
    client_reader = c_sock.makefile("rb")
    started = json.loads(client_reader.readline())
    assert started["event"] == "started"

    c_sock.sendall(encode_jsonl(TerminateRequest()))
    events: list[dict[str, object]] = []
    while True:
        raw = client_reader.readline()
        assert raw
        frame = json.loads(raw)
        events.append(frame)
        if frame.get("event") == "exit":
            break
    assert done.wait(timeout=5.0)
    assert events[-1]["event"] == "exit"
    # R2-2: SIGTERM (-15) must be normalized to POSIX 128 + 15 = 143.
    assert events[-1]["code"] == 143

    _close_quietly(client_reader, c_sock, s_reader, s_writer, s_sock)


def test_daemon_run_sigkill_fallback_normalizes_to_137(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wrapper = _write_fake_wrapper(tmp_path)
    monkeypatch.setattr(daemon, "self_wayport_cmd", lambda: [sys.executable, str(fake_wrapper)])
    real_terminate = daemon._terminate_process_group

    def fast_terminate(
        proc: subprocess.Popen[bytes],
        *,
        term_timeout: float = 0.2,
        kill_timeout: float = 0.5,
    ) -> None:
        real_terminate(proc, term_timeout=term_timeout, kill_timeout=kill_timeout)

    monkeypatch.setattr(daemon, "_terminate_process_group", fast_terminate)

    c_sock, s_sock = socket.socketpair()
    c_sock.sendall(encode_jsonl(RunAppRequest(cmd=["ignoreterm"], vsock_port=5100)))
    s_reader = s_sock.makefile("rb")
    s_writer = s_sock.makefile("wb")
    done = threading.Event()

    def serve() -> None:
        try:
            daemon.serve_control_stream(s_reader, s_writer, oneshot=True)
        finally:
            done.set()

    threading.Thread(target=serve, daemon=True).start()
    client_reader = c_sock.makefile("rb")
    started = json.loads(client_reader.readline())
    assert started["event"] == "started"

    events: list[dict[str, object]] = []
    sent_terminate = False
    while True:
        raw = client_reader.readline()
        assert raw
        frame = json.loads(raw)
        events.append(frame)
        stdout_so_far = "".join(
            str(ev["data"]) for ev in events if ev.get("event") == "stdout"
        )
        if not sent_terminate and "READY" in stdout_so_far:
            c_sock.sendall(encode_jsonl(TerminateRequest()))
            sent_terminate = True
        if frame.get("event") == "exit":
            break
    assert done.wait(timeout=5.0)
    # SIGTERM was ignored, SIGKILL (-9) fallback must normalize to 128 + 9 = 137.
    assert events[-1]["event"] == "exit"
    assert events[-1]["code"] == 137

    _close_quietly(client_reader, c_sock, s_reader, s_writer, s_sock)


def test_daemon_run_eof_terminates_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wrapper = _write_fake_wrapper(tmp_path)
    monkeypatch.setattr(daemon, "self_wayport_cmd", lambda: [sys.executable, str(fake_wrapper)])

    c_sock, s_sock = socket.socketpair()
    c_sock.sendall(encode_jsonl(RunAppRequest(cmd=["sleep", "30"], vsock_port=5100)))
    s_reader = s_sock.makefile("rb")
    s_writer = s_sock.makefile("wb")
    done = threading.Event()

    def serve() -> None:
        try:
            daemon.serve_control_stream(s_reader, s_writer, oneshot=True)
        finally:
            done.set()

    threading.Thread(target=serve, daemon=True).start()
    client_reader = c_sock.makefile("rb")
    started = json.loads(client_reader.readline())
    assert started["event"] == "started"

    client_reader.close()
    c_sock.close()
    assert done.wait(timeout=5.0)
    _close_quietly(s_reader, s_writer, s_sock)


def test_query_local_vsock_cid_parse_and_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = tmp_path / "vsock"
    dev.write_bytes(b"")
    seen_requests: list[int] = []

    def fake_ioctl(fd: int, request: int, buf: bytearray, mutate: bool) -> int:
        seen_requests.append(request)
        buf[:] = struct.pack("<I", 3)
        return 0

    monkeypatch.setattr(daemon.fcntl, "ioctl", fake_ioctl)
    assert daemon.query_local_vsock_cid(dev) == 3
    assert seen_requests == [IOCTL_VM_SOCKETS_GET_LOCAL_CID]

    for bad_value in (0, 1, 2, VMADDR_CID_ANY):
        def fake_ioctl_bad(
            fd: int, request: int, buf: bytearray, mutate: bool, value: int = bad_value
        ) -> int:
            buf[:] = struct.pack("<I", value)
            return 0

        monkeypatch.setattr(daemon.fcntl, "ioctl", fake_ioctl_bad)
        assert daemon.query_local_vsock_cid(dev) is None

    def failing_ioctl(fd: int, request: int, buf: bytearray, mutate: bool) -> int:
        raise OSError("not a vsock device")

    monkeypatch.setattr(daemon.fcntl, "ioctl", failing_ioctl)
    assert daemon.query_local_vsock_cid(dev) is None
    assert daemon.query_local_vsock_cid(tmp_path / "missing-vsock") is None


def test_streaming_sessions_break_immediately_on_error_event(tmp_path: Path) -> None:
    # R2-1: SSHStreamingSession must stop at ErrorEvent before stream EOF.
    fake_err = tmp_path / "fake_error_stream.py"
    fake_err.write_text(
        "import json, sys\n"
        "sys.stdout.write(json.dumps({'event': 'error', 'error': 'boom'}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "sys.stdin.read()\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(fake_err)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    ssh_session = SSHStreamingSession(proc)
    ssh_events: list[object] = []
    ssh_done = threading.Event()

    def consume_ssh() -> None:
        try:
            ssh_events.extend(ssh_session.iter_events())
        finally:
            ssh_done.set()

    threading.Thread(target=consume_ssh, daemon=True).start()
    try:
        assert ssh_done.wait(timeout=3.0), "SSHStreamingSession blocked after ErrorEvent"
    finally:
        ssh_session.close()
    assert len(ssh_events) == 1
    assert isinstance(ssh_events[0], ErrorEvent)
    assert ssh_events[0].error == "boom"

    # R2-1: VsockStreamingSession must stop at ErrorEvent while the socket stays open.
    client, server = socket.socketpair()
    server.sendall(encode_jsonl(ErrorEvent(error="boom")))
    vsock_session = VsockStreamingSession(client)
    vsock_events: list[object] = []
    vsock_done = threading.Event()

    def consume_vsock() -> None:
        try:
            vsock_events.extend(vsock_session.iter_events())
        finally:
            vsock_done.set()

    threading.Thread(target=consume_vsock, daemon=True).start()
    try:
        assert vsock_done.wait(timeout=3.0), "VsockStreamingSession blocked after ErrorEvent"
    finally:
        vsock_session.close()
        _close_quietly(server)
    assert len(vsock_events) == 1
    assert isinstance(vsock_events[0], ErrorEvent)
    assert vsock_events[0].error == "boom"


# ------------------------------------------------------------------------------
# 2. VsockControlTransport
# ------------------------------------------------------------------------------


def test_vsock_transport_rpc_over_injected_socketpair(
    tmp_path: Path, guest_apps: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(daemon, "query_local_vsock_cid", lambda *_a, **_k: 5)
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = VsockControlTransport(cfg, connect_fn=_serving_connect_fn())

    ping = transport.ping()
    assert ping.ok is True
    assert ping.build_id == get_build_id()
    assert ping.vsock_cid == 5
    assert transport.resolve_expected_vsock_cid() == 3

    apps = transport.list_apps()
    assert [app.id for app in apps] == ["demo", "other"]
    assert "Name=Demo App" in transport.get_desktop("demo")
    with pytest.raises(TransportError, match="Desktop file not found"):
        transport.get_desktop("missing")

    assert transport.get_icon("demo-icon") == (".svg", b"<svg>demo</svg>")
    assert transport.get_icon("missing-icon") is None
    assert transport.get_icon("") is None

    bundle = transport.export_bundle(["demo", "nope"])
    assert [item.app_id for item in bundle.items] == ["demo"]
    assert bundle.missing == ["nope"]

    ok, detail = transport.check_health()
    assert ok is True
    assert "VSOCK guest daemon reachable" in detail


def test_vsock_transport_build_mismatch_warns_but_stays_operational(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pings = {"count": 0}

    def connect_fn() -> socket.socket:
        client, server = socket.socketpair()

        def serve() -> None:
            reader = server.makefile("rb")
            writer = server.makefile("wb")
            try:
                req = decode_jsonl(reader.readline(), ControlRequest)
                assert isinstance(req, PingRequest)
                pings["count"] += 1
                writer.write(
                    encode_jsonl(
                        PingResponse(
                            ok=True,
                            version="0.1.0",
                            build_id="deadbeef0000",
                            capabilities=["export_bundle"],
                        )
                    )
                )
                writer.flush()
            finally:
                reader.close()
                writer.close()
                server.close()

        threading.Thread(target=serve, daemon=True).start()
        return client

    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = VsockControlTransport(cfg, connect_fn=connect_fn)
    info = transport.ensure_guest_ready()
    assert info.ok is True
    err = capsys.readouterr().err
    assert "[WARN]" in err
    assert "deadbeef0000" in err
    assert get_build_id() in err
    # Memoized verified ping: a second call does not re-ping or re-warn.
    assert transport.ensure_guest_ready() is info
    assert pings["count"] == 1
    assert capsys.readouterr().err == ""


def test_vsock_transport_resolve_cid_requires_configured_cid(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=None, require_target=False)
    transport = VsockControlTransport(cfg, connect_fn=lambda: socket.socketpair()[0])
    with pytest.raises(TransportError, match="CID"):
        transport.resolve_expected_vsock_cid()


def test_vsock_transport_start_app_session_streams_and_terminates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wrapper = _write_fake_wrapper(tmp_path)
    monkeypatch.setattr(daemon, "self_wayport_cmd", lambda: [sys.executable, str(fake_wrapper)])
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = VsockControlTransport(cfg, connect_fn=_serving_connect_fn())

    with transport.start_app_session(
        RunAppRequest(cmd=["exit7"], vsock_port=5100, unix_sock=None)
    ) as session:
        events = list(session.iter_events())
    assert isinstance(events[0], StartedEvent)
    assert session.pid == events[0].pid
    assert any(isinstance(ev, StdoutEvent) and "CMD:exit7" in ev.data for ev in events)
    assert any(isinstance(ev, StderrEvent) and "ERR:exit7" in ev.data for ev in events)
    assert isinstance(events[-1], ExitEvent)
    assert events[-1].code == 7

    # Unix socket transport path and explicit termination
    session2 = transport.start_app_session(
        RunAppRequest(cmd=["sleep", "30"], unix_sock="/tmp/wayport-ssh-test.sock")
    )
    seen: list[object] = []
    for ev in session2.iter_events():
        seen.append(ev)
        if isinstance(ev, StartedEvent):
            session2.terminate()
    assert isinstance(seen[-1], ExitEvent)
    assert seen[-1].code == 143
    session2.close()


def test_vsock_transport_start_tray_session_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_tray = tmp_path / "fake_tray.py"
    fake_tray.write_text(
        "import sys\n"
        "sys.stderr.write('TRAY:' + ' '.join(sys.argv[1:]) + '\\n')\n"
        "sys.stderr.flush()\n"
        "sys.exit(3)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(daemon, "self_wayport_cmd", lambda: [sys.executable, str(fake_tray)])
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = VsockControlTransport(cfg, connect_fn=_serving_connect_fn())

    with pytest.raises(TransportError):
        transport.start_tray_session(vsock_port=None)

    session = transport.start_tray_session(vsock_port=5001, debug=True)
    events = list(session.iter_events())
    session.close()
    assert isinstance(events[0], StartedEvent)
    assert any(
        isinstance(ev, StderrEvent)
        and "TRAY:guest tray-agent --vsock 5001 --debug" in ev.data
        for ev in events
    )
    assert isinstance(events[-1], ExitEvent)
    assert events[-1].code == 3


# ------------------------------------------------------------------------------
# 3. SSH helpers & SSHControlTransport
# ------------------------------------------------------------------------------


def test_control_master_socket_path_short_and_private(
    tmp_path: Path, short_runtime: Path
) -> None:
    paths = _paths(tmp_path, short_runtime)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    sock = control_master_socket_path(cfg, paths)
    assert sock is not None
    assert sock.name.startswith("cm-")
    assert sock.name.endswith(".sock")
    assert len(str(sock).encode("utf-8")) < 96
    assert sock.parent == paths.runtime_dir / "wayport"
    assert sock.parent.stat().st_mode & 0o777 == 0o700

    not_a_dir = tmp_path / "not-a-dir"
    not_a_dir.write_text("x", encoding="utf-8")
    bad_paths = dataclasses.replace(paths, runtime_dir=not_a_dir)
    assert control_master_socket_path(cfg, bad_paths) is None


def test_build_ssh_base_cmd_control_master_toggles(
    tmp_path: Path, short_runtime: Path
) -> None:
    paths = _paths(tmp_path, short_runtime)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    cmd = build_ssh_base_cmd(cfg, paths=paths)
    assert cmd[0] == "ssh"
    assert "BatchMode=yes" in cmd
    assert "ConnectTimeout=10" in cmd
    assert "ServerAliveInterval=15" in cmd
    assert "ServerAliveCountMax=3" in cmd
    assert "ControlMaster=auto" in cmd
    assert "ControlPersist=60" in cmd
    control_paths = [arg for arg in cmd if arg.startswith("ControlPath=")]
    assert len(control_paths) == 1
    assert control_paths[0] != "ControlPath=none"
    assert cmd[-1] == "alice@vm"

    cmd_no = build_ssh_base_cmd(cfg, paths=paths, use_control_master=False)
    assert "ControlMaster=no" in cmd_no
    assert [arg for arg in cmd_no if arg.startswith("ControlPath=")] == ["ControlPath=none"]
    assert cmd_no[-1] == "alice@vm"


def test_quote_remote_guest_path_expands_home_and_quotes() -> None:
    assert quote_remote_guest_path("~/.local/bin", "wayport") == '"$HOME"/.local/bin/wayport'
    assert (
        quote_remote_guest_path("~/opt/my bin", "wayport")
        == '"$HOME"/\'opt/my bin/wayport\''
    )
    assert quote_remote_guest_path("/opt/wayport/bin", "wayport") == "/opt/wayport/bin/wayport"
    assert quote_remote_guest_path("/opt/my bin", "wayport") == "'/opt/my bin/wayport'"
    assert quote_remote_guest_path("~", "wayport") == '"$HOME"/wayport'
    assert quote_remote_guest_path(".", "wayport") == "wayport"

    tricky = quote_remote_guest_path("~/x; rm -rf /", "wayport")
    assert tricky.startswith('"$HOME"/\'')
    assert tricky.endswith("'")

    env = {**os.environ, "HOME": "/fake home"}
    res = subprocess.run(
        ["bash", "-c", f"printf %s {quote_remote_guest_path('~/opt/my bin', 'wayport')}"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout == "/fake home/opt/my bin/wayport"


def test_ssh_transport_dev_bundle_deploy_and_wrapper_execution(
    tmp_path: Path, short_runtime: Path
) -> None:
    home = tmp_path / "sandbox-home"
    home.mkdir()
    runtime = short_runtime
    env_paths = {"HOME": str(home), "XDG_RUNTIME_DIR": str(runtime)}
    paths = resolve_host_paths(env=env_paths, home=home, uid=os.getuid())
    cfg = build_runtime_config(mode="hybrid", vm_target="alice@vm", env=env_paths)

    captured: list[tuple[list[str], bytes | None]] = []

    def local_run(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        captured.append((list(cmd), input))
        remote = cmd[-1]
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["WAYPORT_GUEST_PYTHON"] = sys.executable
        if remote.endswith("guest daemon --oneshot"):
            if not (home / ".local" / "bin" / "wayport").is_file():
                return subprocess.run(
                    ["bash", "-c", remote],
                    input=input,
                    capture_output=True,
                    env=env,
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=encode_jsonl(
                    PingResponse(
                        ok=True,
                        build_id=get_build_id(),
                        capabilities=["export_bundle"],
                    )
                ),
                stderr=b"",
            )
        return subprocess.run(
            ["bash", "-c", remote],
            input=input,
            capture_output=True,
            env=env,
        )

    transport = SSHControlTransport(cfg, paths=paths, run_fn=local_run)
    ping = transport.ping()
    assert ping.ok is True
    assert ping.build_id == get_build_id()

    # ControlMaster args are present on the first SSH invocation.
    first_cmd = captured[0][0]
    assert first_cmd[0] == "ssh"
    assert "BatchMode=yes" in first_cmd
    assert "ControlMaster=auto" in first_cmd
    assert any(arg.startswith("ControlPath=") for arg in first_cmd)
    assert first_cmd[-2] == "alice@vm"

    # Atomic dev-bundle deployment layout.
    deploy_cmds = [cmd for cmd, _ in captured if ".wayport-src.tmp.$$" in cmd[-1]]
    assert len(deploy_cmds) == 1
    deploy_remote = deploy_cmds[0][-1]
    assert ".wayport-src.tmp.$$" in deploy_remote
    assert ".wayport.tmp.$$" in deploy_remote
    assert "chmod 0755" in deploy_remote
    assert "mv -f" in deploy_remote
    bin_dir = home / ".local" / "bin"
    wrapper_path = bin_dir / "wayport"
    assert wrapper_path.is_file()
    assert os.access(wrapper_path, os.X_OK)
    assert (bin_dir / ".wayport-src" / "wayport" / "__init__.py").is_file()
    assert not list(bin_dir.glob(".wayport-src.tmp.*"))
    assert not list(bin_dir.glob(".wayport.tmp.*"))
    wrapper_text = wrapper_path.read_text(encoding="utf-8")
    assert wrapper_text.startswith("#!/usr/bin/env sh\n")
    assert "WAYPORT_GUEST_PYTHON" in wrapper_text
    assert ".wayport-src" in wrapper_text
    assert '-m wayport "$@"' in wrapper_text

    # The deployed wrapper runs the synced source bundle via WAYPORT_GUEST_PYTHON.
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["WAYPORT_GUEST_PYTHON"] = sys.executable
    res = subprocess.run(
        ["bash", "-c", f'"{wrapper_path}" --version'],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert wayport.__version__ in res.stdout

    # Deployment marker recorded and verified ping memoized.
    marker = paths.cache_dir / f"deployed-{cfg.target_cache_key}.json"
    assert marker.is_file()
    assert json.loads(marker.read_text(encoding="utf-8"))["build_id"] == get_build_id()
    before = len(captured)
    assert transport.ensure_guest_ready() is ping
    assert len(captured) == before


def test_ssh_transport_snapshot_revert_redeploys(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    events: list[str] = []
    deploy_cmds: list[str] = []
    state = {"stale": True}

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        remote = cmd[-1]
        if remote.endswith("guest daemon --oneshot"):
            events.append("ping")
            build = "old-snapshot-build" if state["stale"] else get_build_id()
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=encode_jsonl(PingResponse(ok=True, build_id=build)),
                stderr=b"",
            )
        events.append("deploy")
        deploy_cmds.append(remote)
        state["stale"] = False
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    ping = transport.ensure_guest_ready()
    assert ping.build_id == get_build_id()
    assert events == ["ping", "deploy", "ping"]
    assert len(deploy_cmds) == 1
    assert ".wayport-src.tmp.$$" in deploy_cmds[0]

    # Simulate the VM reverting to an older snapshot, then using a fresh transport.
    state["stale"] = True
    events.clear()
    transport2 = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    ping2 = transport2.ensure_guest_ready()
    assert ping2.build_id == get_build_id()
    assert events == ["ping", "deploy", "ping"]
    assert len(deploy_cmds) == 2

    events.clear()
    assert transport2.ensure_guest_ready() is ping2
    assert transport2.ping() is ping2
    assert events == []


def test_ssh_transport_rpc_methods_with_fake_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    captured: list[list[str]] = []

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        captured.append(list(cmd))
        raw = (input or b"").decode("utf-8").strip()
        op = json.loads(raw)["op"]
        if op == "ping":
            stdout = encode_jsonl(
                PingResponse(ok=True, build_id=get_build_id(), capabilities=["export_bundle"])
            )
        elif op == "list_apps":
            stdout = encode_jsonl(
                ListAppsResponse(ok=True, apps=[AppEntry(id="demo", name="Demo App")])
            )
        elif op == "get_desktop":
            if '"missing"' in raw:
                stdout = encode_jsonl(ErrorResponse(ok=False, error="Desktop file not found"))
            else:
                stdout = encode_jsonl(
                    DesktopResponse(ok=True, content="[Desktop Entry]\nName=Demo\n")
                )
        elif op == "get_icon":
            if "absent" in raw:
                stdout = encode_jsonl(ErrorResponse(ok=False, error="Icon not found"))
            else:
                stdout = encode_jsonl(
                    IconResponse(
                        ok=True,
                        ext=".png",
                        b64=base64.b64encode(b"PNG").decode("ascii"),
                    )
                )
        elif op == "export_bundle":
            stdout = encode_jsonl(
                ExportBundleResponse(
                    ok=True,
                    items=[
                        ExportedAppItem(
                            app_id="demo",
                            desktop_content="[Desktop Entry]\nName=Demo\n",
                        )
                    ],
                    missing=["ghost"],
                )
            )
        else:
            return subprocess.CompletedProcess(cmd, 255, stdout=b"", stderr=b"Connection refused")
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b"")

    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    assert transport.list_apps() == [AppEntry(id="demo", name="Demo App")]
    assert "Name=Demo" in transport.get_desktop("demo")
    with pytest.raises(TransportError, match="Desktop file not found"):
        transport.get_desktop("missing")
    assert transport.get_icon("demo-icon") == (".png", b"PNG")
    assert transport.get_icon("absent") is None
    assert transport.get_icon("") is None
    bundle = transport.export_bundle(["demo", "ghost"])
    assert [item.app_id for item in bundle.items] == ["demo"]
    assert bundle.missing == ["ghost"]
    assert transport.remote_wayport_command() == ['"$HOME"/.local/bin/wayport']
    assert transport.cfg.target_id == cfg.target_id

    # SSH exit failure surfaces a clear TransportError.
    def failing_runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        if (input or b"").find(b'"op":"ping"') >= 0:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=encode_jsonl(PingResponse(ok=True, build_id=get_build_id())),
                stderr=b"",
            )
        return subprocess.CompletedProcess(cmd, 255, stdout=b"", stderr=b"Connection refused")

    failing = SSHControlTransport(cfg, paths=paths, run_fn=failing_runner)
    with pytest.raises(TransportError, match="Connection refused"):
        failing.list_apps()
    ok, detail = failing.check_health()
    assert ok is False
    assert "Connection refused" in detail


def test_ssh_transport_compiled_deploy_atomic_and_arch_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    payload = b"\x7fELFfake-compiled-binary"
    fake_exe = tmp_path / "fake-wayport-bin"
    fake_exe.write_bytes(payload)
    captured: list[tuple[list[str], bytes | None]] = []

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        captured.append((list(cmd), input))
        if cmd[-1].strip() == "uname -m":
            return subprocess.CompletedProcess(cmd, 0, stdout=b"x86_64\n", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(
        ssh_transport,
        "resolve_compiled_binary_path",
        lambda: fake_exe.resolve(),
    )
    monkeypatch.setattr(
        ssh_transport,
        "platform",
        types.SimpleNamespace(machine=lambda: "x86_64"),
    )
    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    transport._deploy_guest_binary()
    assert len(captured) == 2
    assert captured[0][0][-1] == "uname -m"
    deploy_cmd, deploy_input = captured[1]
    remote = deploy_cmd[-1]
    assert ".wayport.tmp.$$" in remote
    assert "cat >" in remote
    assert "chmod 0755" in remote
    assert "mv -f" in remote
    assert remote.endswith('"$HOME"/.local/bin/wayport')
    assert deploy_input == payload

    captured.clear()
    monkeypatch.setattr(
        ssh_transport,
        "platform",
        types.SimpleNamespace(machine=lambda: "aarch64"),
    )
    with pytest.raises(TransportError, match="does not match"):
        transport._deploy_guest_binary()
    assert len(captured) == 1


def test_ssh_transport_resolve_expected_vsock_cid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)

    def no_ssh_runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        raise AssertionError("resolve_expected_vsock_cid must not call ssh when CID is configured")

    cfg_with_cid = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm", vsock_cid=4)
    transport_cid = SSHControlTransport(cfg_with_cid, paths=paths, run_fn=no_ssh_runner)
    assert transport_cid.resolve_expected_vsock_cid() == 4

    cfg_no_cid = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")

    def ping_runner_with_cid(cid: int | None):
        def runner(
            cmd: list[str],
            *,
            input: bytes | None = None,
            capture_output: bool = False,
            **kwargs: object,
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=encode_jsonl(
                    PingResponse(ok=True, build_id=get_build_id(), vsock_cid=cid)
                ),
                stderr=b"",
            )

        return runner

    transport_none = SSHControlTransport(
        cfg_no_cid, paths=paths, run_fn=ping_runner_with_cid(None)
    )
    with pytest.raises(TransportError, match="Could not determine guest AF_VSOCK CID"):
        transport_none.resolve_expected_vsock_cid()

    transport_reserved = SSHControlTransport(
        cfg_no_cid, paths=paths, run_fn=ping_runner_with_cid(2)
    )
    with pytest.raises(TransportError, match="Could not determine guest AF_VSOCK CID"):
        transport_reserved.resolve_expected_vsock_cid()

    transport_ok = SSHControlTransport(cfg_no_cid, paths=paths, run_fn=ping_runner_with_cid(9))
    assert transport_ok.resolve_expected_vsock_cid() == 9


def test_ssh_transport_start_app_session_streams_over_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    fake_stream = tmp_path / "fake_stream.py"
    fake_stream.write_text(
        "import json, sys\n"
        "line = sys.stdin.readline()\n"
        "sys.stdout.write(json.dumps({'event': 'started', 'pid': 4242}) + '\\n')\n"
        "sys.stdout.write(json.dumps({'event': 'stdout', 'data': 'hello\\n'}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "term = sys.stdin.readline()\n"
        "sys.stdout.write(json.dumps({'event': 'exit', 'code': 0}) + '\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    popped: list[list[str]] = []

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=encode_jsonl(PingResponse(ok=True, build_id=get_build_id())),
            stderr=b"",
        )

    def popen_fn(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        popped.append(list(cmd))
        return subprocess.Popen(
            [sys.executable, str(fake_stream)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner, popen_fn=popen_fn)
    session = transport.start_app_session(RunAppRequest(cmd=["app"], vsock_port=5100))
    events = []
    for ev in session.iter_events():
        events.append(ev)
        if isinstance(ev, StartedEvent):
            session.terminate()
    session.close()

    assert isinstance(events[0], StartedEvent)
    assert events[0].pid == 4242
    assert any(isinstance(ev, StdoutEvent) and ev.data == "hello\n" for ev in events)
    assert isinstance(events[-1], ExitEvent)
    assert events[-1].code == 0
    assert session.pid == 4242

    assert len(popped) == 1
    cmd = popped[0]
    assert cmd[0] == "ssh"
    assert "ControlMaster=no" in cmd
    assert cmd[-2] == "alice@vm"
    assert cmd[-1] == '"$HOME"/.local/bin/wayport guest daemon --oneshot'


def test_ssh_transport_start_tray_session_commands(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg_ssh = _cfg(tmp_path, mode="ssh", vm_target="alice@vm")
    cfg_hybrid = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=encode_jsonl(PingResponse(ok=True, build_id=get_build_id())),
            stderr=b"",
        )

    spawned: list[tuple[list[str], dict[str, object]]] = []

    def popen_fn(cmd: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        spawned.append((list(cmd), dict(kwargs)))
        return subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    transport_ssh = SSHControlTransport(
        cfg_ssh, paths=paths, run_fn=runner, popen_fn=popen_fn
    )
    with pytest.raises(TransportError):
        transport_ssh.start_tray_session(vsock_port=None, stdio=False)

    proc = transport_ssh.start_tray_session(vsock_port=None, stdio=True)
    cmd, kwargs = spawned[-1]
    assert cmd[0] == "ssh"
    assert "ControlMaster=no" in cmd
    assert cmd[-2] == "alice@vm"
    assert cmd[-1] == '"$HOME"/.local/bin/wayport guest tray-agent --stdio'
    assert kwargs["stdin"] == subprocess.PIPE
    assert kwargs["stdout"] == subprocess.PIPE
    assert proc.stdin is not None
    proc.stdin.close()
    proc.wait(timeout=5)
    proc.stdout.close()  # type: ignore[union-attr]
    proc.stderr.close()  # type: ignore[union-attr]

    transport_hybrid = SSHControlTransport(
        cfg_hybrid, paths=paths, run_fn=runner, popen_fn=popen_fn
    )
    proc2 = transport_hybrid.start_tray_session(vsock_port=5001, debug=True)
    cmd2, kwargs2 = spawned[-1]
    assert cmd2[-1] == '"$HOME"/.local/bin/wayport guest tray-agent --vsock 5001 --debug'
    assert kwargs2["stdin"] == subprocess.PIPE
    assert kwargs2["stdout"] == subprocess.DEVNULL
    assert proc2.stdin is not None
    proc2.stdin.close()
    proc2.wait(timeout=5)
    proc2.stdout.close()  # type: ignore[union-attr]
    proc2.stderr.close()  # type: ignore[union-attr]


def test_ssh_transport_install_guest_service_remote_commands(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    calls: list[tuple[list[str], bytes | None]] = []

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((list(cmd), input))
        if "loginctl" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Linger=yes\n", stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    transport.install_guest_service(local=False)

    deploy_calls = [(cmd, inp) for cmd, inp in calls if ".wayport-src.tmp.$$" in cmd[-1]]
    assert len(deploy_calls) == 1
    assert deploy_calls[0][1] is not None
    unit_calls = [(cmd, inp) for cmd, inp in calls if "wayport-guest.service" in cmd[-1]]
    assert len(unit_calls) == 1
    unit_cmd, unit_input = unit_calls[0]
    assert unit_input is not None
    unit_text = unit_input.decode("utf-8")
    assert "ExecStart=" in unit_text
    assert "guest daemon --control-port 5000" in unit_text
    unit_remote = unit_cmd[-1]
    assert 'unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"' in unit_remote
    assert '"$unit_dir/.wayport-guest.service.tmp.$$"' in unit_remote
    assert 'chmod 0644 "$unit_dir/.wayport-guest.service.tmp.$$"' in unit_remote
    assert (
        'mv -f "$unit_dir/.wayport-guest.service.tmp.$$" '
        '"$unit_dir/wayport-guest.service"'
    ) in unit_remote
    assert "cat > ~/.config/systemd/user" not in unit_remote
    assert "systemctl --user daemon-reload" in unit_remote
    assert "systemctl --user enable --now wayport-guest.service" in unit_remote
    assert "systemctl --user restart wayport-guest.service" in unit_remote
    assert any("loginctl" in cmd[-1] for cmd, _ in calls)


def test_ssh_transport_install_guest_service_resets_ping_cache(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    ping_inputs: list[bytes] = []

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        raw = input or b""
        if "loginctl" in cmd[-1]:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Linger=yes\n", stderr=b"")
        if b'"op":"ping"' in raw:
            ping_inputs.append(raw)
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=encode_jsonl(PingResponse(ok=True, build_id=get_build_id())),
                stderr=b"",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    first = transport.ensure_guest_ready()
    assert first.ok is True
    assert len(ping_inputs) == 1

    transport.install_guest_service(local=False)
    assert transport._ping_cache is None
    second = transport.ensure_guest_ready()
    assert second.ok is True
    assert len(ping_inputs) == 2


def test_ssh_transport_install_guest_service_uses_xdg_config_home_atomically(
    tmp_path: Path,
) -> None:
    home = tmp_path / "guest-home"
    home.mkdir()
    xdg_config = tmp_path / "guest-config"
    xdg_config.mkdir()
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    systemctl_stub = stub_bin / "systemctl"
    systemctl_stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    systemctl_stub.chmod(0o755)

    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@vm")

    def runner(
        cmd: list[str],
        *,
        input: bytes | None = None,
        capture_output: bool = False,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[bytes]:
        remote = cmd[-1]
        if "loginctl" in remote:
            return subprocess.CompletedProcess(cmd, 0, stdout=b"Linger=yes\n", stderr=b"")
        if remote.endswith("guest daemon --oneshot"):
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=encode_jsonl(PingResponse(ok=True, build_id=get_build_id())),
                stderr=b"",
            )
        env = os.environ.copy()
        env["HOME"] = str(home)
        env["XDG_CONFIG_HOME"] = str(xdg_config)
        env["PATH"] = f"{stub_bin}:{env.get('PATH', '')}"
        return subprocess.run(
            ["bash", "-c", remote],
            input=input,
            capture_output=True,
            env=env,
        )

    transport = SSHControlTransport(cfg, paths=paths, run_fn=runner)
    transport.install_guest_service(local=False)

    unit_dir = xdg_config / "systemd" / "user"
    unit_path = unit_dir / "wayport-guest.service"
    assert unit_path.is_file()
    assert "ExecStart=" in unit_path.read_text(encoding="utf-8")
    assert not list(unit_dir.glob(".wayport-guest.service.tmp.*"))
    assert not (home / ".config" / "systemd" / "user" / "wayport-guest.service").exists()


def test_ssh_transport_remote_install_requires_target(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3, require_target=False)
    paths = _paths(tmp_path)
    transport = SSHControlTransport(
        cfg,
        paths=paths,
        run_fn=lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b""),
    )
    with pytest.raises(TransportError, match="install-guest"):
        transport.install_guest_service(local=False)


def test_vsock_transport_install_guest_service_requires_local(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = VsockControlTransport(cfg, connect_fn=lambda: socket.socketpair()[0])
    with pytest.raises(TransportError, match="--local"):
        transport.install_guest_service(local=False)
