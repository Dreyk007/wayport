# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the event-driven host application runner."""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import socket
import sys
import threading
import time
import types
from collections.abc import Iterator, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from wayport.config import HostPaths, RuntimeConfig, build_runtime_config, resolve_host_paths
from wayport.constants import IDLE_INHIBIT_MASK, LEGACY_WAYPIPE_PROTOCOL_MASKS
from wayport.host import runner
from wayport.protocol import (
    ControlStreamEvent,
    ErrorResponse,
    ExitEvent,
    PingResponse,
    RunAppRequest,
    StartedEvent,
    StdoutEvent,
)
from wayport.stream_bridge import clear_waypipe_version_cache


class _FakeSession:
    def __init__(self, events: Sequence[Any], pid: int = 4321) -> None:
        self.pid = pid
        self._events = list(events)
        self.terminated = False
        self.closed = False

    def iter_events(self) -> Iterator[ControlStreamEvent | ErrorResponse]:
        yield from self._events

    def terminate(self) -> None:
        self.terminated = True

    def close(self) -> None:
        self.closed = True


class _FakeTransport:
    def __init__(
        self,
        remote_runtime_dir: Path,
        *,
        cid: int = 3,
        session: _FakeSession | None = None,
    ) -> None:
        self.ping = PingResponse(
            ok=True,
            version="0.3.0",
            runtime_dir=str(remote_runtime_dir),
            vsock_cid=cid,
        )
        self.cid = cid
        self.session = session if session is not None else _FakeSession([ExitEvent(code=0)])
        self.requests: list[RunAppRequest] = []
        self.ensure_calls = 0

    def ensure_guest_ready(self) -> PingResponse:
        self.ensure_calls += 1
        return self.ping

    def resolve_expected_vsock_cid(self) -> int:
        return self.cid

    def remote_wayport_command(self) -> list[str]:
        return ["/usr/local/bin/wayport"]

    def start_app_session(self, req: RunAppRequest) -> _FakeSession:
        self.requests.append(req)
        return self.session


def _make_cfg(
    tmp_path: Path,
    *,
    mode: str,
    auto_start_tray: bool = False,
    **overrides: Any,
) -> RuntimeConfig:
    cfg = build_runtime_config(
        mode=mode,
        vm_target="guest@example-vm",
        vsock_cid=3 if mode == "vsock" else None,
        auto_start_tray=auto_start_tray,
        require_target=True,
        env={
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        },
    )
    if overrides:
        cfg = replace(cfg, **overrides)
    return cfg


def _make_paths(tmp_path: Path) -> HostPaths:
    return resolve_host_paths(
        env={
            "HOME": str(tmp_path / "home"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        }
    )


def _assert_runtime_dir_clean(paths: HostPaths) -> None:
    runtime_dir = paths.runtime_dir
    if runtime_dir.exists():
        assert list(runtime_dir.iterdir()) == []


def _write_fake_waypipe(tmp_path: Path) -> Path:
    script = tmp_path / "fake_waypipe.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, socket, sys, time\n"
        "args = sys.argv[1:]\n"
        "if '--version' in args:\n"
        "    print(os.environ.get('FAKE_WAYPIPE_VERSION', 'waypipe 0.11.2'))\n"
        "    sys.exit(0)\n"
        "if '-s' in args:\n"
        "    sock_path = args[args.index('-s') + 1]\n"
        "    try:\n"
        "        os.unlink(sock_path)\n"
        "    except FileNotFoundError:\n"
        "        pass\n"
        "    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "    s.bind(sock_path)\n"
        "    s.listen(8)\n"
        "exit_after = os.environ.get('FAKE_WAYPIPE_EXIT_AFTER')\n"
        "if exit_after is not None:\n"
        "    time.sleep(float(exit_after))\n"
        "    marker = os.environ.get('FAKE_WAYPIPE_EXIT_MARKER')\n"
        "    if marker:\n"
        "        pathlib.Path(marker).write_text(str(os.getpid()), encoding='utf-8')\n"
        "    sys.exit(int(os.environ.get('FAKE_WAYPIPE_EXIT_CODE', '0')))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _write_fake_ssh(tmp_path: Path) -> Path:
    script = tmp_path / "fake_ssh.py"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        "marker = os.environ.get('FAKE_SSH_MARKER')\n"
        "if marker:\n"
        "    pathlib.Path(marker).write_text(str(os.getpid()), encoding='utf-8')\n"
        "wait_for = os.environ.get('FAKE_SSH_WAIT_FOR')\n"
        "if wait_for:\n"
        "    deadline = time.monotonic() + 5.0\n"
        "    while not pathlib.Path(wait_for).exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.005)\n"
        "post_delay = float(os.environ.get('FAKE_SSH_POST_WAIT_DELAY', '0'))\n"
        "if post_delay:\n"
        "    time.sleep(post_delay)\n"
        "delay = float(os.environ.get('FAKE_SSH_DELAY', '0'))\n"
        "if delay:\n"
        "    time.sleep(delay)\n"
        "sys.exit(int(os.environ.get('FAKE_SSH_EXIT_CODE', '0')))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _make_unix_listener(path: Path) -> socket.socket:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(4)
    return listener


# ------------------------------------------------------------------------------
# SSH mode
# ------------------------------------------------------------------------------


@pytest.mark.parametrize("exit_code", [0, 7])
def test_ssh_mode_propagates_guest_exit_codes(tmp_path, monkeypatch, exit_code):
    monkeypatch.setenv("FAKE_SSH_EXIT_CODE", str(exit_code))
    monkeypatch.delenv("FAKE_SSH_MARKER", raising=False)
    monkeypatch.delenv("FAKE_SSH_DELAY", raising=False)
    fake_ssh = _write_fake_ssh(tmp_path)
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=False)
    transport = _FakeTransport(tmp_path / "remote-run")
    tray_calls: list[RuntimeConfig] = []

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app", "--flag"],
        transport=transport,
        ensure_tray_fn=tray_calls.append,
        build_ssh_cmd_fn=lambda _cfg: [str(fake_ssh), "guest@example-vm"],
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == exit_code
    assert tray_calls == []
    assert transport.ensure_calls == 1
    assert transport.requests == []
    _assert_runtime_dir_clean(paths)


def test_build_ssh_command_orders_forward_before_destination_and_forwards_flags(tmp_path):
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=True)
    paths = _make_paths(tmp_path)
    cmd = runner._build_ssh_command(
        cfg,
        paths,
        lambda _cfg: ["ssh", "guest@example-vm"],
        remote_sock="/run/user/1000/wayport-ssh-abc.sock",
        local_forward_target="/tmp/run/proxy.sock",
        remote_cmd=["/usr/local/bin/wayport"],
        cmd_tokens=["/usr/bin/code", "--new-window"],
    )
    assert cmd[0] == "ssh"
    assert cmd[-2] == "guest@example-vm"
    assert cmd.index("-o") < cmd.index("guest@example-vm")
    assert "ExitOnForwardFailure=yes" in cmd
    forward_spec = cmd[cmd.index("-R") + 1]
    assert forward_spec == "/run/user/1000/wayport-ssh-abc.sock:/tmp/run/proxy.sock"
    remote_tokens = shlex.split(cmd[-1])
    assert remote_tokens[:2] == ["/usr/local/bin/wayport", "guest"]
    assert remote_tokens[2:5] == ["wrapper", "--unix-sock", "/run/user/1000/wayport-ssh-abc.sock"]
    assert "--expect-tray" in remote_tokens
    assert remote_tokens[-3:] == ["--", "/usr/bin/code", "--new-window"]


def test_build_ssh_command_omits_expect_tray_when_auto_start_tray_disabled(tmp_path):
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=False)
    paths = _make_paths(tmp_path)
    cmd = runner._build_ssh_command(
        cfg,
        paths,
        lambda _cfg: ["ssh", "guest@example-vm"],
        remote_sock="/run/user/1000/wayport-ssh-abc.sock",
        local_forward_target="/tmp/run/waypipe.sock",
        remote_cmd=["/usr/local/bin/wayport"],
        cmd_tokens=["/usr/bin/app"],
    )
    remote_tokens = shlex.split(cmd[-1])
    assert "--expect-tray" not in remote_tokens


@pytest.mark.parametrize(
    ("sig", "expected"),
    [(signal.SIGINT, 130), (signal.SIGTERM, 143)],
)
def test_ssh_mode_signals_return_clean_codes_and_clean_temp_sockets(
    tmp_path,
    monkeypatch,
    sig,
    expected,
):
    marker = tmp_path / "ssh_started.marker"
    monkeypatch.setenv("FAKE_SSH_MARKER", str(marker))
    monkeypatch.setenv("FAKE_SSH_DELAY", "60")
    monkeypatch.setenv("FAKE_SSH_EXIT_CODE", "0")
    fake_ssh = _write_fake_ssh(tmp_path)
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=False)
    transport = _FakeTransport(tmp_path / "remote-run")

    def send_signal_when_started() -> None:
        deadline = time.monotonic() + 5.0
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if marker.exists():
            os.kill(os.getpid(), sig)

    sender = threading.Thread(target=send_signal_when_started, daemon=True)
    sender.start()
    try:
        rc = runner.run_guest_application(
            cfg,
            ["/usr/bin/app"],
            transport=transport,
            ensure_tray_fn=lambda _cfg: None,
            build_ssh_cmd_fn=lambda _cfg: [str(fake_ssh), "guest@example-vm"],
            waypipe_bin=str(fake_waypipe),
            paths=paths,
        )
    finally:
        sender.join(timeout=2.0)
    assert marker.exists()
    assert rc == expected
    _assert_runtime_dir_clean(paths)


# ------------------------------------------------------------------------------
# VSOCK & hybrid modes (mocked AF_VSOCK listener)
# ------------------------------------------------------------------------------


def test_vsock_mode_forwards_request_options_and_skips_tray_when_disabled(
    tmp_path,
    monkeypatch,
):
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    listener = _make_unix_listener(tmp_path / "fake-vsock.sock")
    created_ports: list[tuple[int, int]] = []

    def fake_create_listener(port_min: int, port_max: int) -> tuple[socket.socket, int]:
        created_ports.append((port_min, port_max))
        return listener, 5100

    monkeypatch.setattr(runner, "_create_vsock_listener", fake_create_listener)
    session = _FakeSession(
        [StartedEvent(pid=999), StdoutEvent(data="hello\n"), ExitEvent(code=7)]
    )
    transport = _FakeTransport(tmp_path / "remote-run", cid=3, session=session)
    cfg = _make_cfg(
        tmp_path,
        mode="vsock",
        auto_start_tray=False,
        enable_portal_routing=False,
        enable_singleton_takeover=False,
        vulkan_use_lvp=False,
        guest_locale="ru_RU.UTF-8",
    )
    tray_calls: list[RuntimeConfig] = []

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app", "--flag"],
        transport=transport,
        ensure_tray_fn=tray_calls.append,
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 7
    assert tray_calls == []
    assert created_ports == [(cfg.app_port_min, cfg.app_port_max)]
    assert len(transport.requests) == 1
    req = transport.requests[0]
    assert req.cmd == ["/usr/bin/app", "--flag"]
    assert req.vsock_port == 5100
    assert req.expect_tray is False
    assert req.enable_portal_routing is False
    assert req.enable_singleton_takeover is False
    assert req.vulkan_use_lvp is False
    assert req.guest_locale == "ru_RU.UTF-8"
    assert req.compression == cfg.compression
    assert req.no_gpu == cfg.no_gpu
    assert session.terminated
    assert session.closed
    _assert_runtime_dir_clean(paths)


def test_vsock_mode_auto_start_tray_invokes_ensure_and_sets_expect_tray(
    tmp_path,
    monkeypatch,
):
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    listener = _make_unix_listener(tmp_path / "fake-vsock.sock")
    monkeypatch.setattr(
        runner,
        "_create_vsock_listener",
        lambda _min, _max: (listener, 5199),
    )
    session = _FakeSession([ExitEvent(code=0)])
    transport = _FakeTransport(tmp_path / "remote-run", cid=3, session=session)
    cfg = _make_cfg(tmp_path, mode="vsock", auto_start_tray=True)
    tray_calls: list[RuntimeConfig] = []

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app"],
        transport=transport,
        ensure_tray_fn=tray_calls.append,
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 0
    assert tray_calls == [cfg]
    assert transport.requests[0].expect_tray is True
    assert transport.requests[0].vsock_port == 5199
    _assert_runtime_dir_clean(paths)


def test_hybrid_mode_uses_start_app_session_and_expected_cid(tmp_path, monkeypatch):
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    listener = _make_unix_listener(tmp_path / "fake-vsock.sock")
    monkeypatch.setattr(
        runner,
        "_create_vsock_listener",
        lambda _min, _max: (listener, 5101),
    )
    session = _FakeSession([ExitEvent(code=3)])
    transport = _FakeTransport(tmp_path / "remote-run", cid=7, session=session)
    cfg = _make_cfg(tmp_path, mode="hybrid", auto_start_tray=False)

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app"],
        transport=transport,
        ensure_tray_fn=lambda _cfg: None,
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 3
    assert len(transport.requests) == 1
    assert transport.requests[0].vsock_port == 5101
    assert transport.requests[0].expect_tray is False
    _assert_runtime_dir_clean(paths)


# ------------------------------------------------------------------------------
# Stage 6: host waypipe protocol mask gating
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fake_version", "legacy_masks_expected"),
    [("waypipe 0.11.2", False), ("waypipe 0.8.6", True)],
)
def test_vsock_mode_gates_legacy_masks_on_host_waypipe_version(
    tmp_path,
    monkeypatch,
    fake_version,
    legacy_masks_expected,
):
    clear_waypipe_version_cache()
    monkeypatch.setenv("FAKE_WAYPIPE_VERSION", fake_version)
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    listener = _make_unix_listener(tmp_path / "fake-vsock.sock")
    monkeypatch.setattr(
        runner,
        "_create_vsock_listener",
        lambda _min, _max: (listener, 5100),
    )
    captured_masks: list[tuple[tuple[bytes, bytes], ...]] = []

    def fake_accept_loop(
        listener_sock,
        waypipe_sock_path,
        *,
        expected_cid,
        masks,
        stop_event,
        debug=False,
    ):
        captured_masks.append(masks)
        thread = threading.Thread(target=lambda: None)
        thread.start()
        return thread

    monkeypatch.setattr(runner, "_start_bridge_accept_loop", fake_accept_loop)
    session = _FakeSession([ExitEvent(code=0)])
    transport = _FakeTransport(tmp_path / "remote-run", cid=3, session=session)
    cfg = _make_cfg(tmp_path, mode="vsock", auto_start_tray=False)
    assert cfg.compression == "none"

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app"],
        transport=transport,
        ensure_tray_fn=lambda _cfg: None,
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 0
    assert len(captured_masks) == 1
    masks = captured_masks[0]
    if legacy_masks_expected:
        assert masks == (IDLE_INHIBIT_MASK, *LEGACY_WAYPIPE_PROTOCOL_MASKS)
    else:
        assert masks == (IDLE_INHIBIT_MASK,)
        needles = {needle for needle, _replacement in LEGACY_WAYPIPE_PROTOCOL_MASKS}
        assert all(mask[0] not in needles for mask in masks)
        assert all(b"ext_data_control_manager_v1" not in mask[0] for mask in masks)
        assert all(b"xdg_toplevel_icon_manager_v1" not in mask[0] for mask in masks)
    _assert_runtime_dir_clean(paths)


@pytest.mark.parametrize(
    ("fake_version", "legacy_masks_expected"),
    [("waypipe 0.11.2", False), ("waypipe 0.8.6", True)],
)
def test_ssh_mode_gates_legacy_masks_on_host_waypipe_version(
    tmp_path,
    monkeypatch,
    fake_version,
    legacy_masks_expected,
):
    clear_waypipe_version_cache()
    monkeypatch.setenv("FAKE_WAYPIPE_VERSION", fake_version)
    fake_waypipe = _write_fake_waypipe(tmp_path)
    fake_ssh = _write_fake_ssh(tmp_path)
    paths = _make_paths(tmp_path)
    captured_masks: list[tuple[tuple[bytes, bytes], ...]] = []

    def fake_proxy_loop(
        proxy_listener,
        waypipe_sock_path,
        *,
        masks,
        stop_event,
        debug=False,
    ):
        captured_masks.append(masks)
        thread = threading.Thread(target=lambda: None)
        thread.start()
        return thread

    monkeypatch.setattr(runner, "_start_ssh_proxy_loop", fake_proxy_loop)
    cfg = _make_cfg(
        tmp_path,
        mode="ssh",
        auto_start_tray=False,
        compression="none",
    )
    transport = _FakeTransport(tmp_path / "remote-run")

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app"],
        transport=transport,
        ensure_tray_fn=lambda _cfg: None,
        build_ssh_cmd_fn=lambda _cfg: [str(fake_ssh), "guest@example-vm"],
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 0
    assert len(captured_masks) == 1
    masks = captured_masks[0]
    if legacy_masks_expected:
        assert masks == (IDLE_INHIBIT_MASK, *LEGACY_WAYPIPE_PROTOCOL_MASKS)
    else:
        assert masks == (IDLE_INHIBIT_MASK,)
    _assert_runtime_dir_clean(paths)


# ------------------------------------------------------------------------------
# Round 2 fixes R3-1 / R3-2
# ------------------------------------------------------------------------------


def test_run_coordinator_wait_for_wakeup_timeout_and_wakeup():
    coord = runner._RunCoordinator()
    try:
        started = time.monotonic()
        assert coord.wait_for_wakeup(timeout=0.05) is False
        assert time.monotonic() - started >= 0.03
        coord.wake()
        assert coord.wait_for_wakeup(timeout=1.0) is True
    finally:
        coord.close()


@pytest.mark.parametrize("mode", ["vsock", "hybrid"])
def test_client_exit_grace_preserves_late_guest_exit_code(tmp_path, monkeypatch, mode):
    marker = tmp_path / "waypipe_exited.marker"
    monkeypatch.setenv("FAKE_WAYPIPE_EXIT_MARKER", str(marker))
    monkeypatch.setenv("FAKE_WAYPIPE_EXIT_AFTER", "0.05")
    monkeypatch.setenv("FAKE_WAYPIPE_EXIT_CODE", "0")
    monkeypatch.delenv("FAKE_SSH_MARKER", raising=False)
    monkeypatch.delenv("FAKE_SSH_DELAY", raising=False)
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    paths.runtime_dir.mkdir(parents=True, exist_ok=True)
    listener = _make_unix_listener(tmp_path / "fake-vsock.sock")
    monkeypatch.setattr(
        runner,
        "_create_vsock_listener",
        lambda _min, _max: (listener, 5100),
    )

    class _DelayedExitSession(_FakeSession):
        def __init__(self, event_marker: Path, code: int) -> None:
            super().__init__([])
            self._event_marker = event_marker
            self._code = code

        def iter_events(self) -> Iterator[ControlStreamEvent | ErrorResponse]:
            deadline = time.monotonic() + 5.0
            while not self._event_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            time.sleep(0.05)
            yield ExitEvent(code=self._code)

    session = _DelayedExitSession(marker, 42)
    transport = _FakeTransport(tmp_path / "remote-run", cid=3, session=session)
    cfg = _make_cfg(tmp_path, mode=mode, auto_start_tray=False)

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app"],
        transport=transport,
        ensure_tray_fn=lambda _cfg: None,
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 42
    _assert_runtime_dir_clean(paths)


def test_ssh_mode_client_exit_grace_preserves_late_ssh_exit_code(
    tmp_path,
    monkeypatch,
):
    marker = tmp_path / "waypipe_exited.marker"
    monkeypatch.setenv("FAKE_WAYPIPE_EXIT_MARKER", str(marker))
    monkeypatch.setenv("FAKE_WAYPIPE_EXIT_AFTER", "0.05")
    monkeypatch.setenv("FAKE_WAYPIPE_EXIT_CODE", "0")
    monkeypatch.setenv("FAKE_SSH_WAIT_FOR", str(marker))
    monkeypatch.setenv("FAKE_SSH_POST_WAIT_DELAY", "0.05")
    monkeypatch.setenv("FAKE_SSH_EXIT_CODE", "42")
    monkeypatch.delenv("FAKE_SSH_MARKER", raising=False)
    monkeypatch.delenv("FAKE_SSH_DELAY", raising=False)
    fake_ssh = _write_fake_ssh(tmp_path)
    fake_waypipe = _write_fake_waypipe(tmp_path)
    paths = _make_paths(tmp_path)
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=False)
    transport = _FakeTransport(tmp_path / "remote-run")

    rc = runner.run_guest_application(
        cfg,
        ["/usr/bin/app"],
        transport=transport,
        ensure_tray_fn=lambda _cfg: None,
        build_ssh_cmd_fn=lambda _cfg: [str(fake_ssh), "guest@example-vm"],
        waypipe_bin=str(fake_waypipe),
        paths=paths,
    )
    assert rc == 42
    _assert_runtime_dir_clean(paths)


def test_format_remote_prog_token_preserves_already_quoted_tokens():
    assert runner._format_remote_prog_token('"$HOME"/.local/bin/wayport') == (
        '"$HOME"/.local/bin/wayport'
    )
    assert runner._format_remote_prog_token("'/opt/my app/wayport'") == (
        "'/opt/my app/wayport'"
    )
    assert runner._format_remote_prog_token("/usr/bin/wayport") == "/usr/bin/wayport"
    assert runner._format_remote_prog_token("my prog") == "'my prog'"


def test_build_ssh_command_keeps_home_expansion_and_quotes_spaced_args(tmp_path):
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=False)
    paths = _make_paths(tmp_path)
    cmd = runner._build_ssh_command(
        cfg,
        paths,
        lambda _cfg: ["ssh", "guest@example-vm"],
        remote_sock="/run/user/1000/wayport-ssh-abc.sock",
        local_forward_target="/tmp/run/waypipe.sock",
        remote_cmd=['"$HOME"/.local/bin/wayport'],
        cmd_tokens=["/usr/bin/app", "my doc.txt"],
    )
    remote_command = cmd[-1]
    assert remote_command.startswith('"$HOME"/.local/bin/wayport guest wrapper ')
    assert "'\"$HOME\"'" not in remote_command
    assert "'my doc.txt'" in remote_command
    assert " /usr/bin/app 'my doc.txt'" in remote_command


def test_build_ssh_command_default_builder_enables_control_master(tmp_path, monkeypatch):
    captured: dict[str, Any] = {}

    def fake_build_ssh_base_cmd(cfg, *, paths=None, use_control_master=True):
        captured["cfg"] = cfg
        captured["paths"] = paths
        captured["use_control_master"] = use_control_master
        return ["ssh", "guest@example-vm"]

    fake_module = types.ModuleType("wayport.ssh")
    fake_module.build_ssh_base_cmd = fake_build_ssh_base_cmd
    monkeypatch.setitem(sys.modules, "wayport.ssh", fake_module)
    cfg = _make_cfg(tmp_path, mode="ssh", auto_start_tray=False)
    paths = _make_paths(tmp_path)
    cmd = runner._build_ssh_command(
        cfg,
        paths,
        None,
        remote_sock="/run/user/1000/wayport-ssh-abc.sock",
        local_forward_target="/tmp/run/waypipe.sock",
        remote_cmd=['"$HOME"/.local/bin/wayport'],
        cmd_tokens=["/usr/bin/app"],
    )
    assert captured["use_control_master"] is True
    assert captured["paths"] == paths
    assert cmd[-1].startswith('"$HOME"/.local/bin/wayport guest wrapper ')
