# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the Python guest wrapper, /proc inspector, and portal session leases."""

from __future__ import annotations

import ast
import contextlib
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest

from wayport.constants import VMADDR_CID_HOST
from wayport.guest import portals as portal_mod
from wayport.guest import proc as guest_proc
from wayport.guest import wrapper
from wayport.guest.portals import PortalSessionLease, setup_portal_routing
from wayport.guest.proc import (
    ProcInfo,
    find_conflicting_singleton_pids,
    find_wayland_display_holders,
    get_ancestor_pids,
    has_other_live_wayport_instance,
    is_chromium_binary,
    matches_app_singleton_target,
    read_proc_environ,
    set_child_subreaper,
)


def _write_proc_entry(
    proc_root: Path,
    pid: int,
    *,
    comm: str,
    exe: str | None = None,
    cmdline: Sequence[str] = (),
    environ: Mapping[str, str] | None = None,
    ppid: int | None = None,
) -> Path:
    pid_dir = proc_root / str(pid)
    pid_dir.mkdir(parents=True)
    (pid_dir / "comm").write_text(comm + "\n", encoding="utf-8")
    if cmdline:
        (pid_dir / "cmdline").write_bytes(
            b"\x00".join(tok.encode("utf-8") for tok in cmdline) + b"\x00"
        )
    else:
        (pid_dir / "cmdline").write_bytes(b"")
    env_raw = b"".join(
        f"{key}={value}".encode() + b"\x00"
        for key, value in (environ or {}).items()
    )
    (pid_dir / "environ").write_bytes(env_raw)
    if exe is not None:
        os.symlink(exe, pid_dir / "exe")
    if ppid is not None:
        (pid_dir / "status").write_text(
            f"Name:\t{comm}\nPPid:\t{ppid}\n",
            encoding="utf-8",
        )
    return pid_dir


def _spawn_sleeper(seconds: float = 30.0) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"]
    )


def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _noop_systemctl(*args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["systemctl", *(str(a) for a in args)], 0, "", "")


_REAL_PORTAL_DEFAULTS = {
    "_default_run_systemctl": portal_mod._default_run_systemctl,
    "_default_run_dbus_update_env": portal_mod._default_run_dbus_update_env,
    "_default_check_portal_ready": portal_mod._default_check_portal_ready,
    "_default_wait_portal_ready": portal_mod._default_wait_portal_ready,
}


@pytest.fixture(autouse=True)
def _isolate_portal_defaults(monkeypatch):
    monkeypatch.setattr(portal_mod, "_default_run_systemctl", _noop_systemctl)
    monkeypatch.setattr(
        portal_mod,
        "_default_run_dbus_update_env",
        lambda *args, **_kwargs: subprocess.CompletedProcess(
            ["dbus-update-activation-environment", *(str(a) for a in args)],
            0,
            "",
            "",
        ),
    )
    monkeypatch.setattr(portal_mod, "_default_check_portal_ready", lambda: True)
    monkeypatch.setattr(
        portal_mod,
        "_default_wait_portal_ready",
        lambda _timeout=2.0: True,
    )
    yield


def _bind_unix_socket(path: Path) -> socket.socket:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(4)
    return sock


def _make_call_recorder(calls: list[tuple[object, ...]]):
    def recorder(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return _noop_systemctl(*args, **kwargs)

    return recorder


def _make_wait_recorder(calls: list[float], result: bool = True):
    def wait(timeout: float = 2.0) -> bool:
        calls.append(timeout)
        return result

    return wait


def _portal_env_assignments() -> list[str]:
    return [f"{key}={value}" for key, value in portal_mod.PORTAL_ACTIVATION_ENV]


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


# ------------------------------------------------------------------------------
# T3.1: Pure-Python /proc inspection (BUG-5, BUG-6)
# ------------------------------------------------------------------------------


def test_get_ancestor_pids_walks_status_chain_and_handles_cycles(tmp_path):
    proc_root = tmp_path / "proc"
    _write_proc_entry(proc_root, 400, comm="leaf", ppid=300)
    _write_proc_entry(proc_root, 300, comm="mid", ppid=200)
    _write_proc_entry(proc_root, 200, comm="top", ppid=1)
    assert get_ancestor_pids(400, proc_root=proc_root) == {400, 300, 200}

    assert get_ancestor_pids(999, proc_root=proc_root) == {999}

    _write_proc_entry(proc_root, 10, comm="cycle-a", ppid=11)
    _write_proc_entry(proc_root, 11, comm="cycle-b", ppid=10)
    assert get_ancestor_pids(10, proc_root=proc_root) == {10, 11}

    _write_proc_entry(proc_root, 12, comm="self-cycle", ppid=12)
    assert get_ancestor_pids(12, proc_root=proc_root) == {12}

    own_ancestors = get_ancestor_pids()
    assert os.getpid() in own_ancestors
    assert os.getppid() in own_ancestors


def test_read_proc_environ_parses_nul_separated_entries(tmp_path):
    proc_root = tmp_path / "proc"
    pid_dir = _write_proc_entry(
        proc_root,
        321,
        comm="demo",
        cmdline=["demo"],
        environ={"WAYLAND_DISPLAY": "wayland-1", "EQ": "a=b"},
    )
    with (pid_dir / "environ").open("ab") as handle:
        handle.write(b"BROKEN_ENTRY\x00=NOKEY\x00")
    parsed = read_proc_environ(321, proc_root=proc_root)
    assert parsed == {"WAYLAND_DISPLAY": "wayland-1", "EQ": "a=b"}


def test_find_wayland_display_holders_exact_match_and_uid_filter(tmp_path):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    _write_proc_entry(
        proc_root,
        100,
        comm="app1",
        exe="/usr/bin/app1",
        cmdline=["app1"],
        environ={"WAYLAND_DISPLAY": "wayland-1"},
    )
    _write_proc_entry(
        proc_root,
        101,
        comm="app10",
        exe="/usr/bin/app10",
        cmdline=["app10"],
        environ={"WAYLAND_DISPLAY": "wayland-10"},
    )
    _write_proc_entry(
        proc_root,
        102,
        comm="app2",
        exe="/usr/bin/app2",
        cmdline=["app2"],
        environ={"WAYLAND_DISPLAY": "wayland-1"},
    )
    _write_proc_entry(
        proc_root,
        103,
        comm="plasmashell",
        exe="/usr/bin/plasmashell",
        cmdline=["plasmashell"],
        environ={"WAYLAND_DISPLAY": "wayland-1"},
    )
    _write_proc_entry(
        proc_root,
        104,
        comm="waypipe",
        exe="/usr/bin/waypipe",
        cmdline=["waypipe", "server"],
        environ={"WAYLAND_DISPLAY": "wayland-1"},
    )
    _write_proc_entry(
        proc_root,
        105,
        comm="appdel",
        exe="/usr/bin/appdel (deleted)",
        cmdline=[],
        environ={"WAYLAND_DISPLAY": "wayland-1"},
    )

    holders = find_wayland_display_holders(
        "wayland-1",
        uid=os.getuid(),
        proc_root=proc_root,
    )
    assert holders == [100, 102, 105]
    assert find_wayland_display_holders(
        "wayland-1",
        uid=os.getuid(),
        exclude_pids={100},
        proc_root=proc_root,
    ) == [102, 105]
    assert find_wayland_display_holders(
        "wayland-1",
        uid=os.getuid() + 1,
        proc_root=proc_root,
    ) == []


@pytest.mark.parametrize(
    ("cmd0", "expected"),
    [
        ("claude", False),
        ("/usr/local/bin/claude", False),
        ("codex", False),
        ("codeblocks", False),
        ("code-tunnel", False),
        ("claude-desktop", True),
        ("/usr/bin/claude-desktop", True),
        ("code", True),
        ("/usr/bin/code", True),
        ("code-bin", True),
        ("google-chrome-stable", True),
    ],
)
def test_is_chromium_binary_exact_matching(cmd0, expected):
    assert is_chromium_binary(cmd0) is expected


def test_matches_app_singleton_target_handles_comm_truncation_and_prefixes():
    truncated = ProcInfo(
        pid=1,
        uid=0,
        comm="telegram-deskto",
        exe_name="telegram-desktop",
        cmdline=("/usr/bin/telegram-desktop",),
        environ={"DISPLAY": ":0"},
    )
    assert matches_app_singleton_target(truncated, "telegram-desktop")
    comm_only = ProcInfo(
        pid=2,
        uid=0,
        comm="telegram-deskto",
        exe_name="",
        cmdline=(),
        environ={"DISPLAY": ":0"},
    )
    assert matches_app_singleton_target(comm_only, "telegram-desktop")

    code_tunnel = ProcInfo(
        pid=3,
        uid=0,
        comm="code-tunnel",
        exe_name="code-tunnel",
        cmdline=("/usr/bin/code-tunnel",),
        environ={"DISPLAY": ":0"},
    )
    assert not matches_app_singleton_target(code_tunnel, "code")

    claude = ProcInfo(
        pid=4,
        uid=0,
        comm="claude",
        exe_name="claude",
        cmdline=("/usr/bin/claude",),
        environ={"DISPLAY": ":0"},
    )
    assert not matches_app_singleton_target(claude, "claude-desktop")
    assert matches_app_singleton_target(claude, "claude")


def test_find_conflicting_singleton_pids_gui_guard_and_display_filter(tmp_path):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    _write_proc_entry(
        proc_root,
        200,
        comm="telegram-deskto",
        exe="/usr/bin/telegram-desktop",
        cmdline=["/usr/bin/telegram-desktop"],
        environ={"WAYLAND_DISPLAY": "wayland-0"},
    )
    _write_proc_entry(
        proc_root,
        201,
        comm="telegram-deskto",
        exe=None,
        cmdline=[],
        environ={"DISPLAY": ":0"},
    )
    _write_proc_entry(
        proc_root,
        202,
        comm="claude",
        exe="/usr/local/bin/claude",
        cmdline=["/usr/local/bin/claude", "--print"],
        environ={},
    )
    _write_proc_entry(
        proc_root,
        203,
        comm="code-tunnel",
        exe="/usr/bin/code-tunnel",
        cmdline=["/usr/bin/code-tunnel"],
        environ={"DISPLAY": ":0"},
    )
    _write_proc_entry(
        proc_root,
        204,
        comm="code",
        exe="/usr/bin/code",
        cmdline=["/usr/bin/code"],
        environ={"WAYLAND_DISPLAY": "wayland-1"},
    )
    _write_proc_entry(
        proc_root,
        205,
        comm="code",
        exe="/usr/bin/code",
        cmdline=["/usr/bin/code"],
        environ={"DISPLAY": ":0"},
    )
    _write_proc_entry(
        proc_root,
        206,
        comm="claude",
        exe="/usr/bin/claude",
        cmdline=["/usr/bin/claude"],
        environ={"DISPLAY": ":0"},
    )
    _write_proc_entry(
        proc_root,
        207,
        comm="claude-desktop",
        exe="/usr/bin/claude-desktop",
        cmdline=["/usr/bin/claude-desktop"],
        environ={"WAYLAND_DISPLAY": "wayland-0"},
    )
    _write_proc_entry(
        proc_root,
        208,
        comm="code",
        exe="/usr/bin/code",
        cmdline=["/usr/bin/code"],
        environ={"WAYLAND_DISPLAY": "wayland-1", "DISPLAY": ":0"},
    )

    def find(target: str) -> list[int]:
        return find_conflicting_singleton_pids(
            target,
            current_wayland_display="wayland-1",
            runtime_dir=tmp_path / "run",
            uid=os.getuid(),
            proc_root=proc_root,
        )

    assert find("telegram-desktop") == [200, 201]
    assert find("claude") == [206, 207]
    assert find("code") == [205]
    assert find("claude-desktop") == [207]


def test_find_conflicting_singleton_pids_protects_live_wayport_sessions(tmp_path):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    live_sock = _bind_unix_socket(runtime_dir / "wayland-live")
    desktop_sock = _bind_unix_socket(runtime_dir / "wayland-0")
    try:
        _write_proc_entry(
            proc_root,
            300,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-live-relative",
                "WAYLAND_DISPLAY": "wayland-live",
            },
        )
        _write_proc_entry(
            proc_root,
            301,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-live-absolute",
                "WAYLAND_DISPLAY": str(runtime_dir / "wayland-live"),
            },
        )
        (runtime_dir / "wayland-dead").write_text("not a socket", encoding="utf-8")
        _write_proc_entry(
            proc_root,
            302,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-missing",
                "WAYLAND_DISPLAY": "wayland-missing",
            },
        )
        _write_proc_entry(
            proc_root,
            303,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-nonsocket",
                "WAYLAND_DISPLAY": "wayland-dead",
            },
        )
        _write_proc_entry(
            proc_root,
            304,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={"WAYLAND_DISPLAY": "wayland-0"},
        )
        _write_proc_entry(
            proc_root,
            305,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={"DISPLAY": ":0"},
        )

        matches = find_conflicting_singleton_pids(
            "qoder",
            current_wayland_display="wayland-current",
            runtime_dir=runtime_dir,
            uid=os.getuid(),
            proc_root=proc_root,
        )
        assert matches == [302, 303, 304, 305]
    finally:
        for sock in (live_sock, desktop_sock):
            with contextlib.suppress(OSError):
                sock.close()


def test_has_other_live_wayport_instance_filters_instances_displays_and_binaries(
    tmp_path,
):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    live_sock = _bind_unix_socket(runtime_dir / "wayland-1")
    try:
        _write_proc_entry(
            proc_root,
            400,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-other",
                "WAYLAND_DISPLAY": "wayland-1",
            },
        )

        def check(target: str, instance_id: str, root: Path = proc_root) -> bool:
            return has_other_live_wayport_instance(
                target,
                current_instance_id=instance_id,
                runtime_dir=runtime_dir,
                uid=os.getuid(),
                proc_root=root,
            )

        assert check("qoder", "wp-current") is True
        assert check("qoder", "wp-other") is False
        assert check("antigravity", "wp-current") is False

        proc_root2 = tmp_path / "proc2"
        proc_root2.mkdir()
        (runtime_dir / "wayland-dead").write_text("not a socket", encoding="utf-8")
        _write_proc_entry(
            proc_root2,
            401,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_INSTANCE_ID": "wp-local",
                "WAYLAND_DISPLAY": "wayland-1",
            },
        )
        _write_proc_entry(
            proc_root2,
            402,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-dead",
                "WAYLAND_DISPLAY": "wayland-dead",
            },
        )
        _write_proc_entry(
            proc_root2,
            403,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-nodisplay",
            },
        )
        assert check("qoder", "wp-current", proc_root2) is False

        _write_proc_entry(
            proc_root2,
            404,
            comm="qoder",
            exe="/usr/bin/qoder",
            cmdline=["/usr/bin/qoder"],
            environ={
                "WAYPORT_SESSION": "1",
                "WAYPORT_INSTANCE_ID": "wp-absolute",
                "WAYLAND_DISPLAY": str(runtime_dir / "wayland-1"),
            },
        )
        assert check("qoder", "wp-current", proc_root2) is True
    finally:
        with contextlib.suppress(OSError):
            live_sock.close()


# ------------------------------------------------------------------------------
# T3.2: PortalSessionLease (BUG-8)
# ------------------------------------------------------------------------------


def test_portal_lease_backup_multi_session_and_restore(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    portal_conf = config_home / "xdg-desktop-portal" / "portals.conf"
    portal_conf.parent.mkdir(parents=True)
    original = "[preferred]\ndefault=gnome\n"
    portal_conf.write_text(original, encoding="utf-8")
    backup = portal_conf.parent / "portals.conf.wayport-bak"
    xdg_override = (
        config_home
        / "systemd"
        / "user"
        / "xdg-desktop-portal.service.d"
        / "wayport.conf"
    )
    kde_override = (
        config_home
        / "systemd"
        / "user"
        / "plasma-xdg-desktop-portal-kde.service.d"
        / "wayport.conf"
    )
    socket1 = _bind_unix_socket(runtime_dir / "wayland-1")
    socket2 = _bind_unix_socket(runtime_dir / "wayland-2")
    calls1: list[tuple[object, ...]] = []
    calls2: list[tuple[object, ...]] = []
    dbus1: list[tuple[object, ...]] = []
    dbus2: list[tuple[object, ...]] = []
    wait1: list[float] = []
    wait2: list[float] = []
    checks2: list[bool] = []

    def check_ready_2() -> bool:
        checks2.append(True)
        return True

    sleeper1 = _spawn_sleeper()
    sleeper2 = _spawn_sleeper()
    try:
        lease1 = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper1.pid,
            run_systemctl=_make_call_recorder(calls1),
            run_dbus_update_env=_make_call_recorder(dbus1),
            wait_portal_ready=_make_wait_recorder(wait1),
        )
        lease2 = PortalSessionLease(
            wayland_display="wayland-2",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper2.pid,
            run_systemctl=_make_call_recorder(calls2),
            run_dbus_update_env=_make_call_recorder(dbus2),
            check_portal_ready=check_ready_2,
            wait_portal_ready=_make_wait_recorder(wait2),
        )
        lease1.acquire()
        wayland_host = runtime_dir / "wayland-host"
        assert wayland_host.is_symlink()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        lease_file1 = (
            runtime_dir / "wayport" / "portal-sessions" / f"{sleeper1.pid}.json"
        )
        assert json.loads(lease_file1.read_text(encoding="utf-8")) == {
            "pid": sleeper1.pid,
            "wayland_display": "wayland-1",
        }
        managed = portal_conf.read_text(encoding="utf-8")
        assert managed == portal_mod.MANAGED_PORTALS_CONF
        assert managed.startswith(
            "# Managed by wayport — do not edit while sessions are active\n"
        )
        assert "default=kde\n" in managed
        assert "gtk" not in managed
        assert "gnome-keyring" not in managed
        assert "org.freedesktop.impl.portal.Secret=kwallet\n" in managed
        assert "org.freedesktop.impl.portal.FileChooser=kde\n" in managed
        assert "org.freedesktop.impl.portal.Settings=kde\n" in managed
        assert "org.freedesktop.impl.portal.Notification=none\n" in managed
        assert "org.freedesktop.impl.portal.Inhibit=none\n" in managed
        assert "org.freedesktop.impl.portal.Background=none\n" in managed
        assert "org.freedesktop.impl.portal.GlobalShortcuts=none\n" in managed
        assert backup.read_text(encoding="utf-8") == original
        for override in (xdg_override, kde_override):
            text = override.read_text(encoding="utf-8")
            assert text == portal_mod.PORTAL_SERVICE_OVERRIDE
            assert 'Environment="WAYLAND_DISPLAY=wayland-host"' in text
            assert 'Environment="XDG_SESSION_TYPE=wayland"' in text
            assert 'Environment="QT_QPA_PLATFORM=wayland;offscreen"' in text
            assert 'Environment="QT_QPA_PLATFORMTHEME=kde"' in text
            assert 'Environment="QT_WAYLAND_RECONNECT=1"' in text
            assert 'Environment="XDG_CURRENT_DESKTOP=KDE"' in text
            assert 'Environment="KDE_SESSION_VERSION=6"' in text
        env_assignments = _portal_env_assignments()
        assert calls1 == [
            (
                "unmask",
                "xdg-desktop-portal.service",
                "plasma-xdg-desktop-portal-kde.service",
            ),
            ("set-environment", *env_assignments),
            ("daemon-reload",),
            (
                "restart",
                "plasma-xdg-desktop-portal-kde.service",
                "xdg-desktop-portal.service",
            ),
        ]
        assert dbus1 == [("--systemd", *env_assignments)]
        assert wait1 == [portal_mod.PORTAL_READY_TIMEOUT_SEC]
        assert not any("--no-block" in [str(a) for a in call] for call in calls1)

        # Session 2 joins while Session 1's live socket is pinned: zero-churn acquire.
        lease2.acquire()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        assert backup.read_text(encoding="utf-8") == original
        assert portal_conf.read_text(encoding="utf-8") == managed
        assert calls2 == []
        assert dbus2 == []
        assert wait2 == []
        assert checks2 == [True]

        # Session 1 exits while Session 2 is still alive: keep portals.conf and fail over.
        lease1.close()
        assert portal_conf.read_text(encoding="utf-8") == managed
        assert wayland_host.is_symlink()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-2"
        assert xdg_override.exists()
        assert kde_override.exists()
        assert not lease_file1.exists()
        assert (
            runtime_dir / "wayport" / "portal-sessions" / f"{sleeper2.pid}.json"
        ).exists()
        assert calls1[-1] == (
            "restart",
            "plasma-xdg-desktop-portal-kde.service",
            "xdg-desktop-portal.service",
        )
        assert wait1 == [
            portal_mod.PORTAL_READY_TIMEOUT_SEC,
            portal_mod.PORTAL_READY_TIMEOUT_SEC,
        ]

        # Session 2 exits: last live session restores the original portals.conf headlessly.
        lease2.close()
        assert portal_conf.read_text(encoding="utf-8") == original
        assert not backup.exists()
        assert not wayland_host.is_symlink()
        assert not xdg_override.exists()
        assert not kde_override.exists()
        assert (
            "unset-environment",
            *[key for key, _value in portal_mod.PORTAL_ACTIVATION_ENV],
        ) in calls2
        assert dbus2 == [("WAYLAND_DISPLAY=", "QT_QPA_PLATFORM=wayland;offscreen")]
        assert (
            "stop",
            "plasma-xdg-desktop-portal-kde.service",
            "xdg-desktop-portal.service",
        ) in calls2
        assert not any(
            "try-restart" in [str(a) for a in call] for call in calls2
        )
        assert not any("--no-block" in [str(a) for a in call] for call in calls2)
    finally:
        _stop_process(sleeper1)
        _stop_process(sleeper2)
        for sock in (socket1, socket2):
            with contextlib.suppress(OSError):
                sock.close()


def test_portal_lease_configures_kde_backend_env_and_restarts_both_services(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    calls: list[tuple[object, ...]] = []
    dbus_calls: list[tuple[object, ...]] = []
    wait_calls: list[float] = []

    sleeper = _spawn_sleeper()
    try:
        lease = PortalSessionLease(
            wayland_display="wayland-42",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper.pid,
            run_systemctl=_make_call_recorder(calls),
            run_dbus_update_env=_make_call_recorder(dbus_calls),
            wait_portal_ready=_make_wait_recorder(wait_calls),
        )
        lease.acquire()

        portal_conf = config_home / "xdg-desktop-portal" / "portals.conf"
        conf_text = portal_conf.read_text(encoding="utf-8")
        assert conf_text == portal_mod.MANAGED_PORTALS_CONF
        assert "default=kde\n" in conf_text
        assert "gtk" not in conf_text
        assert "gnome-keyring" not in conf_text
        assert "org.freedesktop.impl.portal.FileChooser=kde\n" in conf_text
        assert "org.freedesktop.impl.portal.Settings=kde\n" in conf_text
        assert "org.freedesktop.impl.portal.Secret=kwallet\n" in conf_text
        assert "org.freedesktop.impl.portal.Notification=none\n" in conf_text
        assert "org.freedesktop.impl.portal.Inhibit=none\n" in conf_text

        xdg_override = (
            config_home
            / "systemd"
            / "user"
            / "xdg-desktop-portal.service.d"
            / "wayport.conf"
        )
        kde_override = (
            config_home
            / "systemd"
            / "user"
            / "plasma-xdg-desktop-portal-kde.service.d"
            / "wayport.conf"
        )
        for path in (xdg_override, kde_override):
            text = path.read_text(encoding="utf-8")
            assert text == portal_mod.PORTAL_SERVICE_OVERRIDE
            assert 'Environment="WAYLAND_DISPLAY=wayland-host"' in text
            assert 'Environment="XDG_SESSION_TYPE=wayland"' in text
            assert 'Environment="QT_QPA_PLATFORM=wayland;offscreen"' in text
            assert 'Environment="QT_QPA_PLATFORMTHEME=kde"' in text
            assert 'Environment="QT_WAYLAND_RECONNECT=1"' in text
            assert 'Environment="XDG_CURRENT_DESKTOP=KDE"' in text
            assert 'Environment="KDE_SESSION_VERSION=6"' in text

        env_assignments = _portal_env_assignments()
        assert calls == [
            (
                "unmask",
                "xdg-desktop-portal.service",
                "plasma-xdg-desktop-portal-kde.service",
            ),
            ("set-environment", *env_assignments),
            ("daemon-reload",),
            (
                "restart",
                "plasma-xdg-desktop-portal-kde.service",
                "xdg-desktop-portal.service",
            ),
        ]
        assert dbus_calls == [("--systemd", *env_assignments)]
        assert wait_calls == [portal_mod.PORTAL_READY_TIMEOUT_SEC]
        assert not any("--no-block" in [str(a) for a in call] for call in calls)

        calls.clear()
        dbus_calls.clear()
        wait_calls.clear()
        lease.close()
        assert not xdg_override.exists()
        assert not kde_override.exists()
        assert calls == [
            ("daemon-reload",),
            (
                "unset-environment",
                *[key for key, _value in portal_mod.PORTAL_ACTIVATION_ENV],
            ),
            (
                "stop",
                "plasma-xdg-desktop-portal-kde.service",
                "xdg-desktop-portal.service",
            ),
        ]
        assert dbus_calls == [("WAYLAND_DISPLAY=", "QT_QPA_PLATFORM=wayland;offscreen")]
        assert wait_calls == []
    finally:
        _stop_process(sleeper)


def test_portal_lease_multi_session_zero_churn_with_live_sockets(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    socket1 = _bind_unix_socket(runtime_dir / "wayland-1")
    socket2 = _bind_unix_socket(runtime_dir / "wayland-2")
    calls1: list[tuple[object, ...]] = []
    calls2: list[tuple[object, ...]] = []
    dbus1: list[tuple[object, ...]] = []
    dbus2: list[tuple[object, ...]] = []
    wait1: list[float] = []
    wait2: list[float] = []
    checks2: list[bool] = []

    def check_ready() -> bool:
        checks2.append(True)
        return True

    sleeper1 = _spawn_sleeper()
    sleeper2 = _spawn_sleeper()
    try:
        lease1 = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper1.pid,
            run_systemctl=_make_call_recorder(calls1),
            run_dbus_update_env=_make_call_recorder(dbus1),
            wait_portal_ready=_make_wait_recorder(wait1),
        )
        lease2 = PortalSessionLease(
            wayland_display="wayland-2",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper2.pid,
            run_systemctl=_make_call_recorder(calls2),
            run_dbus_update_env=_make_call_recorder(dbus2),
            check_portal_ready=check_ready,
            wait_portal_ready=_make_wait_recorder(wait2),
        )
        lease1.acquire()
        wayland_host = runtime_dir / "wayland-host"
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"

        lease2.acquire()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        assert calls2 == []
        assert dbus2 == []
        assert wait2 == []
        assert checks2 == [True]
        assert (
            runtime_dir / "wayport" / "portal-sessions" / f"{sleeper2.pid}.json"
        ).exists()

        lease2.close()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        assert calls2 == []
        assert dbus2 == []
        assert (
            config_home / "xdg-desktop-portal" / "portals.conf"
        ).read_text(encoding="utf-8") == portal_mod.MANAGED_PORTALS_CONF

        lease1.close()
        assert not wayland_host.is_symlink()
    finally:
        _stop_process(sleeper1)
        _stop_process(sleeper2)
        for sock in (socket1, socket2):
            with contextlib.suppress(OSError):
                sock.close()


def test_portal_lease_failover_repoints_to_survivor_socket(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    socket1 = _bind_unix_socket(runtime_dir / "wayland-1")
    socket2 = _bind_unix_socket(runtime_dir / "wayland-2")
    calls1: list[tuple[object, ...]] = []
    calls2: list[tuple[object, ...]] = []
    dbus1: list[tuple[object, ...]] = []
    dbus2: list[tuple[object, ...]] = []
    wait1: list[float] = []
    wait2: list[float] = []
    checks2: list[bool] = []

    def check_ready() -> bool:
        checks2.append(True)
        return True

    sleeper1 = _spawn_sleeper()
    sleeper2 = _spawn_sleeper()
    try:
        lease1 = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper1.pid,
            run_systemctl=_make_call_recorder(calls1),
            run_dbus_update_env=_make_call_recorder(dbus1),
            wait_portal_ready=_make_wait_recorder(wait1),
        )
        lease2 = PortalSessionLease(
            wayland_display="wayland-2",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper2.pid,
            run_systemctl=_make_call_recorder(calls2),
            run_dbus_update_env=_make_call_recorder(dbus2),
            check_portal_ready=check_ready,
            wait_portal_ready=_make_wait_recorder(wait2),
        )
        lease1.acquire()
        lease2.acquire()
        wayland_host = runtime_dir / "wayland-host"
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        assert calls2 == []

        calls1_before = len(calls1)
        wait1_before = len(wait1)
        lease1.close()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-2"
        assert calls1[calls1_before:] == [
            (
                "restart",
                "plasma-xdg-desktop-portal-kde.service",
                "xdg-desktop-portal.service",
            )
        ]
        assert wait1[wait1_before:] == [portal_mod.PORTAL_READY_TIMEOUT_SEC]
        assert (
            config_home / "xdg-desktop-portal" / "portals.conf"
        ).read_text(encoding="utf-8") == portal_mod.MANAGED_PORTALS_CONF
        assert (
            config_home
            / "systemd"
            / "user"
            / "plasma-xdg-desktop-portal-kde.service.d"
            / "wayport.conf"
        ).exists()
        lease2.close()
    finally:
        _stop_process(sleeper1)
        _stop_process(sleeper2)
        for sock in (socket1, socket2):
            with contextlib.suppress(OSError):
                sock.close()


def test_portal_lease_headless_close_resets_activation_env(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    calls: list[tuple[object, ...]] = []
    dbus_calls: list[tuple[object, ...]] = []
    wait_calls: list[float] = []
    sleeper = _spawn_sleeper()
    try:
        lease = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper.pid,
            run_systemctl=_make_call_recorder(calls),
            run_dbus_update_env=_make_call_recorder(dbus_calls),
            wait_portal_ready=_make_wait_recorder(wait_calls),
        )
        lease.acquire()
        calls.clear()
        dbus_calls.clear()
        wait_calls.clear()

        lease.close()
        assert not (runtime_dir / "wayland-host").is_symlink()
        assert not (config_home / "xdg-desktop-portal" / "portals.conf").exists()
        assert not (
            config_home
            / "systemd"
            / "user"
            / "xdg-desktop-portal.service.d"
            / "wayport.conf"
        ).exists()
        assert not (
            config_home
            / "systemd"
            / "user"
            / "plasma-xdg-desktop-portal-kde.service.d"
            / "wayport.conf"
        ).exists()
        assert calls == [
            ("daemon-reload",),
            (
                "unset-environment",
                *[key for key, _value in portal_mod.PORTAL_ACTIVATION_ENV],
            ),
            (
                "stop",
                "plasma-xdg-desktop-portal-kde.service",
                "xdg-desktop-portal.service",
            ),
        ]
        assert dbus_calls == [("WAYLAND_DISPLAY=", "QT_QPA_PLATFORM=wayland;offscreen")]
        assert all("--systemd" not in list(call) for call in dbus_calls)
        assert wait_calls == []
        assert not any("--no-block" in [str(a) for a in call] for call in calls)
        assert not any("try-restart" in [str(a) for a in call] for call in calls)
    finally:
        _stop_process(sleeper)


def test_portal_lease_local_desktop_close_restores_wayland0_env(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    wayland0 = _bind_unix_socket(runtime_dir / "wayland-0")
    calls: list[tuple[object, ...]] = []
    dbus_calls: list[tuple[object, ...]] = []
    wait_calls: list[float] = []
    sleeper = _spawn_sleeper()
    try:
        lease = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper.pid,
            run_systemctl=_make_call_recorder(calls),
            run_dbus_update_env=_make_call_recorder(dbus_calls),
            wait_portal_ready=_make_wait_recorder(wait_calls),
        )
        lease.acquire()
        calls.clear()
        dbus_calls.clear()
        wait_calls.clear()

        lease.close()
        assert not (runtime_dir / "wayland-host").is_symlink()
        assert not (config_home / "xdg-desktop-portal" / "portals.conf").exists()
        assert calls == [
            ("daemon-reload",),
            ("unset-environment", "QT_WAYLAND_RECONNECT"),
            (
                "set-environment",
                "WAYLAND_DISPLAY=wayland-0",
                "QT_QPA_PLATFORM=wayland",
            ),
            (
                "try-restart",
                "plasma-xdg-desktop-portal-kde.service",
                "xdg-desktop-portal.service",
            ),
        ]
        assert dbus_calls == [
            (
                "--systemd",
                "WAYLAND_DISPLAY=wayland-0",
                "QT_QPA_PLATFORM=wayland",
            )
        ]
        assert wait_calls == []
        assert not any("--no-block" in [str(a) for a in call] for call in calls)
    finally:
        _stop_process(sleeper)
        with contextlib.suppress(OSError):
            wayland0.close()


def test_portal_lease_injected_systemctl_uses_safe_noop_defaults(tmp_path, monkeypatch):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    socket1 = _bind_unix_socket(runtime_dir / "wayland-1")
    socket2 = _bind_unix_socket(runtime_dir / "wayland-2")
    calls1: list[tuple[object, ...]] = []
    calls2: list[tuple[object, ...]] = []

    def explode(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("real portal default must not be used")

    noop_calls: list[str] = []
    real_noop_dbus = portal_mod._noop_dbus_update_env
    real_always_check = portal_mod._always_ready_check
    real_always_wait = portal_mod._always_ready_wait

    def record_noop_dbus(
        *args: object,
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        noop_calls.append("dbus")
        return real_noop_dbus(*args, **kwargs)

    def record_always_check() -> bool:
        noop_calls.append("check")
        return real_always_check()

    def record_always_wait(timeout: float = 2.0) -> bool:
        noop_calls.append("wait")
        return real_always_wait(timeout)

    monkeypatch.setattr(portal_mod, "_default_run_dbus_update_env", explode)
    monkeypatch.setattr(portal_mod, "_default_check_portal_ready", explode)
    monkeypatch.setattr(portal_mod, "_default_wait_portal_ready", explode)
    monkeypatch.setattr(portal_mod, "_noop_dbus_update_env", record_noop_dbus)
    monkeypatch.setattr(portal_mod, "_always_ready_check", record_always_check)
    monkeypatch.setattr(portal_mod, "_always_ready_wait", record_always_wait)
    sleeper1 = _spawn_sleeper()
    sleeper2 = _spawn_sleeper()
    try:
        lease1 = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper1.pid,
            run_systemctl=_make_call_recorder(calls1),
        )
        lease2 = PortalSessionLease(
            wayland_display="wayland-2",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper2.pid,
            run_systemctl=_make_call_recorder(calls2),
        )
        lease1.acquire()
        assert any(call[0] == "restart" for call in calls1)
        wayland_host = runtime_dir / "wayland-host"
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"

        lease2.acquire()
        assert calls2 == []
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        lease2.close()
        assert calls2 == []
        lease1.close()
        assert set(noop_calls) == {"dbus", "check", "wait"}
    finally:
        _stop_process(sleeper1)
        _stop_process(sleeper2)
        for sock in (socket1, socket2):
            with contextlib.suppress(OSError):
                sock.close()


def test_portal_lease_exclusive_lock_serializes_concurrent_access(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    lock_path = runtime_dir / "wayport" / "portal-sessions.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    external_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(external_fd, fcntl.LOCK_EX)
    sleeper = _spawn_sleeper()
    lease = PortalSessionLease(
        wayland_display="wayland-lock",
        runtime_dir=runtime_dir,
        config_home=config_home,
        pid=sleeper.pid,
        run_systemctl=_noop_systemctl,
    )
    acquired = threading.Event()
    errors: list[Exception] = []

    def worker() -> None:
        try:
            lease.acquire()
            acquired.set()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    try:
        thread.start()
        assert not acquired.wait(0.3)
        assert thread.is_alive()
        assert lock_path.exists()
        fcntl.flock(external_fd, fcntl.LOCK_UN)
        assert acquired.wait(2.0)
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert errors == []
        assert lock_path.exists()
        lease.close()
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(external_fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(external_fd)
        if thread.is_alive():
            thread.join(timeout=1.0)
        _stop_process(sleeper)


def test_default_wait_portal_ready_retries_until_file_chooser_replies(monkeypatch):
    import dbus_fast
    import dbus_fast.aio

    monkeypatch.setattr(
        portal_mod,
        "_default_wait_portal_ready",
        _REAL_PORTAL_DEFAULTS["_default_wait_portal_ready"],
    )
    error_reply = SimpleNamespace(message_type=dbus_fast.MessageType.ERROR)
    ready_reply = SimpleNamespace(message_type=dbus_fast.MessageType.METHOD_RETURN)
    buses: list[object] = []

    class _FakePortalBus:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs
            self.calls = 0
            self.disconnected = False
            self.messages: list[object] = []
            buses.append(self)

        async def connect(self) -> object:
            return self

        async def call(self, message: object) -> object:
            assert message.serial == 0
            self.calls += 1
            message.serial = self.calls
            self.messages.append(message)
            if self.calls == 1:
                return error_reply
            if self.calls == 2:
                raise RuntimeError("portal not ready")
            return ready_reply

        def disconnect(self) -> None:
            self.disconnected = True

    monkeypatch.setattr(dbus_fast.aio, "MessageBus", _FakePortalBus)
    started = time.monotonic()
    assert portal_mod._default_wait_portal_ready(1.0) is True
    assert time.monotonic() - started < 1.0
    assert len(buses) == 1
    bus = buses[0]
    assert bus.calls == 3  # type: ignore[attr-defined]
    assert bus.disconnected is True
    assert bus.kwargs["bus_type"] == dbus_fast.BusType.SESSION
    assert len(bus.messages) == 3
    assert len({id(message) for message in bus.messages}) == 3
    assert [message.serial for message in bus.messages] == [1, 2, 3]
    message = bus.messages[0]
    assert message.destination == "org.freedesktop.portal.Desktop"
    assert message.path == "/org/freedesktop/portal/desktop"
    assert message.interface == "org.freedesktop.DBus.Properties"
    assert message.member == "Get"
    assert message.signature == "ss"
    assert list(message.body) == [
        "org.freedesktop.portal.FileChooser",
        "version",
    ]


def test_default_check_portal_ready_performs_single_probe(monkeypatch):
    import dbus_fast
    import dbus_fast.aio

    monkeypatch.setattr(
        portal_mod,
        "_default_check_portal_ready",
        _REAL_PORTAL_DEFAULTS["_default_check_portal_ready"],
    )
    outcomes: list[object] = [
        RuntimeError("portal unavailable"),
        SimpleNamespace(message_type=dbus_fast.MessageType.METHOD_RETURN),
    ]
    created: list[object] = []

    class _FakeCheckBus:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs
            self.calls = 0
            self.disconnected = False
            created.append(self)

        async def connect(self) -> object:
            return self

        async def call(self, _message: object) -> object:
            self.calls += 1
            outcome = outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        def disconnect(self) -> None:
            self.disconnected = True

    monkeypatch.setattr(dbus_fast.aio, "MessageBus", _FakeCheckBus)
    assert portal_mod._default_check_portal_ready() is False
    assert len(created) == 1
    assert created[0].calls == 1  # type: ignore[attr-defined]
    assert created[0].disconnected is True  # type: ignore[attr-defined]

    assert portal_mod._default_check_portal_ready() is True
    assert len(created) == 2
    assert created[1].calls == 1  # type: ignore[attr-defined]
    assert created[1].disconnected is True  # type: ignore[attr-defined]


def test_default_run_dbus_update_env_invokes_tool(monkeypatch):
    recorded: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(
        cmd: list[str],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(
        portal_mod.shutil,
        "which",
        lambda name: "/usr/bin/dbus-update-activation-environment"
        if name == "dbus-update-activation-environment"
        else None,
    )
    monkeypatch.setattr(portal_mod.subprocess, "run", fake_run)
    res = _REAL_PORTAL_DEFAULTS["_default_run_dbus_update_env"](
        "--systemd",
        "WAYLAND_DISPLAY=wayland-host",
    )
    assert res.returncode == 0
    assert recorded == [
        (
            [
                "/usr/bin/dbus-update-activation-environment",
                "--systemd",
                "WAYLAND_DISPLAY=wayland-host",
            ],
            {
                "capture_output": True,
                "text": True,
                "timeout": 3.0,
                "check": False,
            },
        )
    ]


def test_setup_portal_routing_returns_active_lease_context_manager(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    sleeper = _spawn_sleeper()
    try:
        with setup_portal_routing(
            wayland_display="wayland-7",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper.pid,
            run_systemctl=_noop_systemctl,
        ) as lease:
            assert isinstance(lease, PortalSessionLease)
            wayland_host = runtime_dir / "wayland-host"
            assert wayland_host.is_symlink()
            assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-7"
            assert (config_home / "xdg-desktop-portal" / "portals.conf").exists()
        assert not (runtime_dir / "wayland-host").is_symlink()
        assert not (config_home / "xdg-desktop-portal" / "portals.conf").exists()
    finally:
        _stop_process(sleeper)


def test_portal_lease_prunes_stale_and_repoints_wayland_host_to_survivor(tmp_path):
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    config_home = tmp_path / "config"
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    dead_pid = dead.pid
    lease_dir = runtime_dir / "wayport" / "portal-sessions"
    lease_dir.mkdir(parents=True)
    stale = lease_dir / f"{dead_pid}.json"
    stale.write_text(
        json.dumps({"pid": dead_pid, "wayland_display": "wayland-9"}),
        encoding="utf-8",
    )
    sleeper1 = _spawn_sleeper()
    sleeper2 = _spawn_sleeper()
    try:
        lease1 = PortalSessionLease(
            wayland_display="wayland-1",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper1.pid,
            run_systemctl=_noop_systemctl,
        )
        lease2 = PortalSessionLease(
            wayland_display="wayland-2",
            runtime_dir=runtime_dir,
            config_home=config_home,
            pid=sleeper2.pid,
            run_systemctl=_noop_systemctl,
        )
        lease1.acquire()
        assert not stale.exists()
        lease2.acquire()
        wayland_host = runtime_dir / "wayland-host"
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-2"
        # Simulate wayland-host currently pointing at session 1 while session 2 still lives.
        wayland_host.unlink()
        os.symlink(str(runtime_dir / "wayland-1"), wayland_host)
        lease2.close()
        assert Path(os.readlink(wayland_host)) == runtime_dir / "wayland-1"
        portal_conf = config_home / "xdg-desktop-portal" / "portals.conf"
        assert portal_conf.exists()
        override = (
            config_home
            / "systemd"
            / "user"
            / "xdg-desktop-portal.service.d"
            / "wayport.conf"
        )
        assert override.exists()
        lease1.close()
        assert not wayland_host.is_symlink()
        assert not portal_conf.exists()
        assert not override.exists()
    finally:
        _stop_process(sleeper1)
        _stop_process(sleeper2)


# ------------------------------------------------------------------------------
# T3.3: Guest wrapper inner mode (BUG-5, BUG-8, PERF-2)
# ------------------------------------------------------------------------------


def _prepare_wrapper_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    lang: str | None = "ru_RU.UTF-8",
    lc_all: str | None = None,
    wayland_display: str | None = "wayland-stage3-test",
) -> tuple[Path, Path, Path]:
    runtime_dir = tmp_path / "run"
    config_home = tmp_path / "config"
    home = tmp_path / "home"
    runtime_dir.mkdir(exist_ok=True)
    config_home.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime_dir}/bus")
    monkeypatch.setenv("VK_DRIVER_FILES", "/nonexistent/lvp.json")
    monkeypatch.delenv("VK_ICD_FILENAMES", raising=False)
    if lang is None:
        monkeypatch.delenv("LANG", raising=False)
    else:
        monkeypatch.setenv("LANG", lang)
    if lc_all is None:
        monkeypatch.delenv("LC_ALL", raising=False)
    else:
        monkeypatch.setenv("LC_ALL", lc_all)
    if wayland_display is None:
        monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    else:
        monkeypatch.setenv("WAYLAND_DISPLAY", wayland_display)
    return runtime_dir, config_home, home


def test_wrapper_inner_preserves_locale_skips_notification_wait_and_exits_42(
    monkeypatch,
    tmp_path,
):
    runtime_dir, config_home, _home = _prepare_wrapper_env(monkeypatch, tmp_path)
    out_file = tmp_path / "child_env.txt"
    script = (
        "import os, pathlib, sys\n"
        f"pathlib.Path({str(out_file)!r}).write_text("
        "repr((os.environ.get('LANG'), os.environ.get('LC_ALL'))), encoding='utf-8')\n"
        "sys.exit(42)\n"
    )
    notification_calls: list[float] = []

    def fake_wait(timeout: float = 2.0) -> bool:
        notification_calls.append(timeout)
        return False

    monkeypatch.setattr(wrapper, "wait_for_notification_service", fake_wait)
    kill_calls: list[tuple[int, int]] = []
    real_kill = os.kill

    def recording_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", recording_kill)

    started = time.monotonic()
    rc = wrapper.run_guest_wrapper(
        cmd=[sys.executable, "-c", script],
        inner=True,
        expect_tray=False,
        enable_portal_routing=True,
        enable_singleton_takeover=True,
        vulkan_use_lvp=False,
        guest_locale="C.UTF-8",
    )
    elapsed = time.monotonic() - started
    assert rc == 42
    assert elapsed < 1.0
    assert notification_calls == []
    lang, lc_all = ast.literal_eval(out_file.read_text(encoding="utf-8"))
    assert lang == "ru_RU.UTF-8"
    assert lc_all is None
    ppid = os.getppid()
    assert all(pid != ppid for pid, _sig in kill_calls)
    assert not (runtime_dir / "wayland-host").is_symlink()
    portal_conf = config_home / "xdg-desktop-portal" / "portals.conf"
    assert not portal_conf.exists()
    override = (
        config_home
        / "systemd"
        / "user"
        / "xdg-desktop-portal.service.d"
        / "wayport.conf"
    )
    assert not override.exists()


def test_wrapper_inner_upgrades_c_locale_and_drops_empty_lc_all(monkeypatch, tmp_path):
    _runtime_dir, _config_home, _home = _prepare_wrapper_env(
        monkeypatch,
        tmp_path,
        lang="C",
        lc_all="",
        wayland_display=None,
    )
    out_file = tmp_path / "child_env_c.txt"
    script = (
        "import os, pathlib, sys\n"
        f"pathlib.Path({str(out_file)!r}).write_text("
        "repr((os.environ.get('LANG'), os.environ.get('LC_ALL'))), encoding='utf-8')\n"
        "sys.exit(0)\n"
    )
    rc = wrapper.run_guest_wrapper(
        cmd=[sys.executable, "-c", script],
        inner=True,
        expect_tray=False,
        enable_portal_routing=False,
        enable_singleton_takeover=False,
        vulkan_use_lvp=False,
        guest_locale="C.UTF-8",
    )
    assert rc == 0
    lang, lc_all = ast.literal_eval(out_file.read_text(encoding="utf-8"))
    assert lang == "C.UTF-8"
    assert lc_all is None


def test_inject_chromium_flags_exact_binary_and_existing_flags():
    assert wrapper.inject_chromium_flags(["claude", "--print"]) == ["claude", "--print"]
    assert wrapper.inject_chromium_flags(["codex"]) == ["codex"]
    assert wrapper.inject_chromium_flags(["code", "--ozone-platform=x11"]) == [
        "code",
        "--ozone-platform=x11",
        "--password-store=kwallet6",
    ]
    assert wrapper.inject_chromium_flags(
        ["/usr/bin/claude-desktop", "--password-store=basic"]
    ) == [
        "/usr/bin/claude-desktop",
        "--password-store=basic",
        "--ozone-platform=wayland",
    ]
    full = wrapper.inject_chromium_flags(
        ["google-chrome-stable", "--ozone-platform=wayland", "--password-store=kwallet6"]
    )
    assert full == [
        "google-chrome-stable",
        "--ozone-platform=wayland",
        "--password-store=kwallet6",
    ]


# ------------------------------------------------------------------------------
# Round 2 fixes R3-3 / R3-4
# ------------------------------------------------------------------------------

_SESSION_ENV_KEYS = (
    "WAYPORT_SESSION",
    "WAYPORT_INSTANCE_ID",
    "XDG_SESSION_TYPE",
    "NO_AT_BRIDGE",
    "XDG_CURRENT_DESKTOP",
    "KDE_SESSION_VERSION",
    "GTK_USE_PORTAL",
    "QT_QPA_PLATFORM",
    "QT_QPA_PLATFORMTHEME",
    "GDK_BACKEND",
    "ELECTRON_OZONE_PLATFORM_HINT",
    "MOZ_ENABLE_WAYLAND",
    "SDL_VIDEODRIVER",
)


def test_wrapper_inner_sets_session_env_only_on_child_process(monkeypatch, tmp_path):
    _prepare_wrapper_env(
        monkeypatch,
        tmp_path,
        lang="ru_RU.UTF-8",
        wayland_display=None,
    )
    for key in _SESSION_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    out_file = tmp_path / "child_session_env.json"
    script = (
        "import json, os, pathlib, sys\n"
        f"keys = {list(_SESSION_ENV_KEYS)!r}\n"
        f"pathlib.Path({str(out_file)!r}).write_text("
        "json.dumps({key: os.environ.get(key) for key in keys}), encoding='utf-8')\n"
        "sys.exit(0)\n"
    )
    rc = wrapper.run_guest_wrapper(
        cmd=[sys.executable, "-c", script],
        inner=True,
        expect_tray=False,
        enable_portal_routing=False,
        enable_singleton_takeover=False,
        vulkan_use_lvp=False,
    )
    assert rc == 0
    child = json.loads(out_file.read_text(encoding="utf-8"))
    assert child["WAYPORT_SESSION"] == "1"
    assert child["WAYPORT_INSTANCE_ID"].startswith(f"wp-{os.getpid()}-")
    assert child["XDG_SESSION_TYPE"] == "wayland"
    assert child["NO_AT_BRIDGE"] == "1"
    assert child["XDG_CURRENT_DESKTOP"] == "KDE"
    assert child["KDE_SESSION_VERSION"] == "6"
    assert child["GTK_USE_PORTAL"] == "1"
    assert child["QT_QPA_PLATFORM"] == "wayland"
    assert child["QT_QPA_PLATFORMTHEME"] == "kde"
    assert child["GDK_BACKEND"] == "wayland,x11"
    assert child["ELECTRON_OZONE_PLATFORM_HINT"] == "wayland"
    assert child["MOZ_ENABLE_WAYLAND"] == "1"
    assert child["SDL_VIDEODRIVER"] == "wayland"
    assert "WAYPORT_INSTANCE_ID" not in os.environ
    assert "WAYPORT_SESSION" not in os.environ


def test_apply_session_env_preserves_non_empty_values():
    child_env = {"QT_QPA_PLATFORM": "xcb", "MOZ_ENABLE_WAYLAND": "0"}
    wrapper._apply_session_env(child_env)
    assert child_env["QT_QPA_PLATFORM"] == "xcb"
    assert child_env["MOZ_ENABLE_WAYLAND"] == "0"
    assert child_env["WAYPORT_SESSION"] == "1"
    assert child_env["WAYPORT_INSTANCE_ID"].startswith("wp-")
    assert child_env["XDG_SESSION_TYPE"] == "wayland"


def test_auto_detect_electron_binary_injects_flags_for_unlisted_apps(
    tmp_path,
    monkeypatch,
):
    asar_dir = tmp_path / "asar_app"
    asar_dir.mkdir()
    asar_binary = asar_dir / "myelectronapp"
    asar_binary.write_text("#!/bin/sh\n", encoding="utf-8")
    asar_binary.chmod(0o755)
    (asar_dir / "resources").mkdir()
    (asar_dir / "resources" / "app.asar").write_text("x", encoding="utf-8")

    icu_dir = tmp_path / "icu_app"
    icu_dir.mkdir()
    icu_binary = icu_dir / "thirdparty-electron"
    icu_binary.write_text("#!/bin/sh\n", encoding="utf-8")
    icu_binary.chmod(0o755)
    (icu_dir / "icudtl.dat").write_text("x", encoding="utf-8")

    crashpad_dir = tmp_path / "crashpad_app"
    crashpad_dir.mkdir()
    crashpad_binary = crashpad_dir / "another-app"
    crashpad_binary.write_text("#!/bin/sh\n", encoding="utf-8")
    crashpad_binary.chmod(0o755)
    (crashpad_dir / "chrome_crashpad_handler").write_text("x", encoding="utf-8")

    plain_dir = tmp_path / "plain_app"
    plain_dir.mkdir()
    plain_binary = plain_dir / "plainapp"
    plain_binary.write_text("#!/bin/sh\n", encoding="utf-8")
    plain_binary.chmod(0o755)

    assert wrapper.auto_detect_electron_binary(str(asar_binary)) is True
    assert wrapper.auto_detect_electron_binary(str(icu_binary)) is True
    assert wrapper.auto_detect_electron_binary(str(crashpad_binary)) is True
    assert wrapper.auto_detect_electron_binary(str(plain_binary)) is False

    detected = wrapper.inject_chromium_flags([str(asar_binary), "--user-data-dir=/tmp/x"])
    assert detected[-2:] == [
        "--ozone-platform=wayland",
        "--password-store=kwallet6",
    ]
    assert wrapper.inject_chromium_flags([str(plain_binary)]) == [str(plain_binary)]

    monkeypatch.setattr(wrapper, "AUTO_DETECT_ELECTRON", False)
    assert wrapper.auto_detect_electron_binary(str(asar_binary)) is False
    assert wrapper.inject_chromium_flags([str(asar_binary)]) == [str(asar_binary)]


def _write_qoder_nudge_script(tmp_path: Path) -> Path:
    script = tmp_path / "qoder"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "log = os.environ['NUDGE_LOG']\n"
        "entry = {\n"
        "    'argv': sys.argv[1:],\n"
        "    'display': os.environ.get('DISPLAY'),\n"
        "    'instance': os.environ.get('WAYPORT_INSTANCE_ID'),\n"
        "}\n"
        "with open(log, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(entry) + '\\n')\n"
        "if len(sys.argv) > 1:\n"
        "    time.sleep(float(os.environ.get('NUDGE_PRIMARY_SLEEP', '0')))\n"
        "    sys.exit(int(os.environ.get('NUDGE_PRIMARY_EXIT', '0')))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_electron_shm_nudge_runs_without_display_or_cli_flags(monkeypatch, tmp_path):
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_APPS", ("qoder",))
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_DELAY_SEC", 0.05)
    script = _write_qoder_nudge_script(tmp_path)
    log = tmp_path / "nudge.log"
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "DISPLAY": ":0",
        "NUDGE_LOG": str(log),
        "NUDGE_PRIMARY_SLEEP": "0.3",
        "WAYPORT_INSTANCE_ID": "wp-test-nudge",
    }
    rc = wrapper._run_inner_command([str(script), "--flag"], child_env, "", no_gpu=True)
    assert rc == 0
    entries = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(entries) == 2
    primary, nudge = entries
    assert primary["argv"] == ["--flag"]
    assert primary["display"] == ":0"
    assert primary["instance"] == "wp-test-nudge"
    assert nudge["argv"] == []
    assert nudge["display"] is None
    assert nudge["instance"] == "wp-test-nudge"


def test_electron_shm_nudge_cancelled_early_or_when_gpu_enabled(monkeypatch, tmp_path):
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_APPS", ("qoder",))
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_DELAY_SEC", 0.5)
    script = _write_qoder_nudge_script(tmp_path)
    log = tmp_path / "nudge_cancel.log"
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "DISPLAY": ":0",
        "NUDGE_LOG": str(log),
        "NUDGE_PRIMARY_SLEEP": "0.05",
    }
    started = time.monotonic()
    rc = wrapper._run_inner_command([str(script), "--flag"], child_env, "", no_gpu=True)
    elapsed = time.monotonic() - started
    assert rc == 0
    assert elapsed < 0.4
    entries = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(entries) == 1
    assert entries[0]["argv"] == ["--flag"]

    log.unlink()
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_DELAY_SEC", 0.05)
    child_env["NUDGE_PRIMARY_SLEEP"] = "0.25"
    rc = wrapper._run_inner_command([str(script), "--flag"], child_env, "", no_gpu=False)
    assert rc == 0
    entries = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line
    ]
    assert len(entries) == 1
    assert entries[0]["argv"] == ["--flag"]


def test_has_non_injected_user_args_distinguishes_injected_flags():
    assert wrapper._has_non_injected_user_args([]) is False
    assert (
        wrapper._has_non_injected_user_args(
            ["--ozone-platform=wayland", "--password-store=kwallet6"]
        )
        is False
    )
    assert (
        wrapper._has_non_injected_user_args(
            ["--ozone-platform=wayland", "/path/to/workspace"]
        )
        is True
    )
    assert wrapper._has_non_injected_user_args(["--enable-features=Foo"]) is True


def test_run_inner_command_reactivates_running_qoder_instance(monkeypatch, tmp_path):
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_APPS", ("qoder",))
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_DELAY_SEC", 60.0)
    script = _write_qoder_nudge_script(tmp_path)
    log = tmp_path / "handoff.log"
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    calls: list[dict[str, object]] = []

    def fake_has_other(target_cmd0: str, **kwargs: object) -> bool:
        calls.append({"target": target_cmd0, **kwargs})
        return True

    monkeypatch.setattr(wrapper, "has_other_live_wayport_instance", fake_has_other)
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "DISPLAY": ":0",
        "NUDGE_LOG": str(log),
        "WAYPORT_INSTANCE_ID": "wp-current",
        "XDG_RUNTIME_DIR": str(runtime_dir),
    }
    rc = wrapper._run_inner_command(
        [str(script), "--ozone-platform=wayland", "--password-store=kwallet6"],
        child_env,
        "",
        no_gpu=True,
    )
    assert rc == 0
    entries = _read_jsonl(log)
    assert len(entries) == 2
    primary, reactivation = entries
    assert primary["argv"] == [
        "--ozone-platform=wayland",
        "--password-store=kwallet6",
    ]
    assert primary["display"] == ":0"
    assert primary["instance"] == "wp-current"
    assert reactivation["argv"] == []
    assert reactivation["display"] is None
    assert reactivation["instance"] == "wp-current"
    assert len(calls) == 1
    assert calls[0]["target"] == str(script)
    assert calls[0]["current_instance_id"] == "wp-current"
    assert calls[0]["runtime_dir"] == runtime_dir
    assert {os.getpid(), os.getppid()}.issubset(calls[0]["exclude_pids"])


@pytest.mark.parametrize(
    ("extra_args", "primary_exit", "has_other"),
    [
        (["/path/to/workspace"], "0", True),
        ([], "1", True),
        ([], "0", False),
    ],
)
def test_run_inner_command_skips_reactivation_when_not_applicable(
    monkeypatch,
    tmp_path,
    extra_args,
    primary_exit,
    has_other,
):
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_APPS", ("qoder",))
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_DELAY_SEC", 60.0)
    script = _write_qoder_nudge_script(tmp_path)
    log = tmp_path / "skip.log"
    calls: list[str] = []

    def fake_has_other(target_cmd0: str, **_kwargs: object) -> bool:
        calls.append(target_cmd0)
        return has_other

    monkeypatch.setattr(wrapper, "has_other_live_wayport_instance", fake_has_other)
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "DISPLAY": ":0",
        "NUDGE_LOG": str(log),
        "NUDGE_PRIMARY_EXIT": primary_exit,
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
    }
    args = [
        "--ozone-platform=wayland",
        "--password-store=kwallet6",
        *extra_args,
    ]
    rc = wrapper._run_inner_command(
        [str(script), *args],
        child_env,
        "",
        no_gpu=True,
    )
    assert rc == int(primary_exit)
    entries = _read_jsonl(log)
    assert len(entries) == 1
    assert entries[0]["argv"] == args
    if extra_args or primary_exit != "0":
        assert calls == []
    else:
        assert calls == [str(script)]


def test_fast_fork_loop_terminates_crashpad_only_children(tmp_path):
    set_child_subreaper()
    sleep_bin = shutil.which("sleep") or "/bin/sleep"
    crashpad_bin = tmp_path / "chrome_crashpad_handler"
    shutil.copy2(sleep_bin, crashpad_bin)
    crashpad_bin.chmod(0o755)
    primary = tmp_path / "primary_launcher"
    primary.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        f"subprocess.Popen([{str(crashpad_bin)!r}, '5'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "time.sleep(0.15)\n"
        "sys.exit(0)\n",
        encoding="utf-8",
    )
    primary.chmod(0o755)
    started = time.monotonic()
    rc = wrapper._run_inner_command(
        [str(primary)],
        dict(os.environ),
        "",
        no_gpu=False,
    )
    elapsed = time.monotonic() - started
    assert rc == 0
    assert elapsed < 2.0


def test_run_inner_command_ignores_preexisting_wayland_holder(monkeypatch):
    preexisting_pid = 777001
    holder_calls: list[set[int]] = []

    def fake_holders(display, *, exclude_pids=frozenset(), **kwargs):
        holder_calls.append(set(exclude_pids))
        if preexisting_pid in exclude_pids:
            return []
        return [preexisting_pid]

    monkeypatch.setattr(wrapper, "find_wayland_display_holders", fake_holders)

    started = time.monotonic()
    rc = wrapper._run_inner_command(
        [sys.executable, "-c", "raise SystemExit(0)"],
        dict(os.environ),
        "wayland-r52-preexisting",
        no_gpu=False,
    )
    elapsed = time.monotonic() - started
    assert rc == 0
    assert elapsed < 2.0
    assert len(holder_calls) >= 2
    assert preexisting_pid not in holder_calls[0]
    assert preexisting_pid in holder_calls[1]
    assert {os.getpid(), os.getppid()}.issubset(holder_calls[1])


def test_run_inner_command_waits_for_new_wayland_holder_until_gone(monkeypatch):
    monkeypatch.setattr(wrapper, "DBUS_ACTIVATION_POLL_INTERVAL_SEC", 0.05)
    new_holder_pid = 888001
    started = time.monotonic()
    holder_deadline = started + 0.30
    holder_calls: list[set[int]] = []

    def fake_holders(display, *, exclude_pids=frozenset(), **kwargs):
        holder_calls.append(set(exclude_pids))
        if len(holder_calls) == 1:
            return []
        if time.monotonic() < holder_deadline:
            return [new_holder_pid]
        return []

    monkeypatch.setattr(wrapper, "find_wayland_display_holders", fake_holders)

    rc = wrapper._run_inner_command(
        [sys.executable, "-c", "raise SystemExit(0)"],
        dict(os.environ),
        "wayland-r52-new-holder",
        no_gpu=False,
    )
    elapsed = time.monotonic() - started
    assert rc == 0
    assert elapsed >= 0.25
    assert elapsed < 2.0
    assert len(holder_calls) >= 3
    assert all(new_holder_pid not in excluded for excluded in holder_calls)


def test_run_inner_passes_ancestor_pids_to_singleton_takeover(monkeypatch, tmp_path):
    runtime_dir = tmp_path / "run"
    config_home = tmp_path / "config"
    home = tmp_path / "home"
    runtime_dir.mkdir()
    config_home.mkdir()
    home.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-r52-takeover")
    monkeypatch.setenv("VK_DRIVER_FILES", "/nonexistent/lvp.json")
    monkeypatch.delenv("VK_ICD_FILENAMES", raising=False)

    ancestors = {501, 502, 503}
    monkeypatch.setattr(wrapper, "get_ancestor_pids", lambda *a, **k: set(ancestors))
    monkeypatch.setattr(wrapper, "find_wayland_display_holders", lambda *a, **k: [])
    recorded: list[tuple[object, dict[str, object]]] = []

    def fake_takeover(target_cmd0, **kwargs):
        recorded.append((target_cmd0, kwargs))
        return []

    monkeypatch.setattr(wrapper, "takeover_conflicting_singletons", fake_takeover)
    app = tmp_path / "demo-app"
    app.write_text(f"#!{sys.executable}\nraise SystemExit(0)\n", encoding="utf-8")
    app.chmod(0o755)

    rc = wrapper.run_guest_wrapper(
        cmd=[str(app)],
        inner=True,
        expect_tray=False,
        enable_portal_routing=False,
        enable_singleton_takeover=True,
        vulkan_use_lvp=False,
    )
    assert rc == 0
    assert len(recorded) == 1
    target, kwargs = recorded[0]
    assert target == str(app)
    assert kwargs["current_wayland_display"] == "wayland-r52-takeover"
    assert kwargs["runtime_dir"] == runtime_dir
    assert kwargs["exclude_pids"] == ancestors


def test_run_inner_preserves_live_wayport_qoder_and_triggers_reactivation(
    monkeypatch,
    tmp_path,
):
    runtime_dir, _config_home, _home = _prepare_wrapper_env(
        monkeypatch,
        tmp_path,
        wayland_display="wayland-current",
    )
    monkeypatch.setenv("DISPLAY", ":0")
    log = tmp_path / "e2e_qoder.log"
    monkeypatch.setenv("NUDGE_LOG", str(log))
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_APPS", ("qoder",))
    monkeypatch.setattr(wrapper, "ELECTRON_SHM_NUDGE_DELAY_SEC", 60.0)
    script = _write_qoder_nudge_script(tmp_path)

    live_socket = _bind_unix_socket(runtime_dir / "wayland-live")
    synthetic_proc_root = tmp_path / "proc"
    synthetic_proc_root.mkdir()
    live_qoder_pid = 650001
    _write_proc_entry(
        synthetic_proc_root,
        live_qoder_pid,
        comm="qoder",
        exe="/usr/bin/qoder",
        cmdline=["/usr/bin/qoder"],
        environ={
            "WAYPORT_SESSION": "1",
            "WAYPORT_INSTANCE_ID": "wp-live-other",
            "WAYLAND_DISPLAY": "wayland-live",
        },
    )
    real_iter_user_processes = guest_proc.iter_user_processes

    def synthetic_iter_user_processes(**kwargs: object):
        kwargs["proc_root"] = synthetic_proc_root
        return real_iter_user_processes(**kwargs)

    monkeypatch.setattr(
        guest_proc,
        "iter_user_processes",
        synthetic_iter_user_processes,
    )
    kill_calls: list[tuple[int, int]] = []

    def recording_kill(pid: int, sig: int) -> None:
        kill_calls.append((pid, sig))
        if sig == 0:
            raise ProcessLookupError(pid)

    monkeypatch.setattr(os, "kill", recording_kill)
    try:
        rc = wrapper.run_guest_wrapper(
            cmd=[str(script)],
            inner=True,
            expect_tray=False,
            enable_portal_routing=False,
            enable_singleton_takeover=True,
            vulkan_use_lvp=False,
            guest_locale="C.UTF-8",
        )
    finally:
        with contextlib.suppress(OSError):
            live_socket.close()
    assert rc == 0
    assert not any(
        pid == live_qoder_pid and sig in (signal.SIGTERM, signal.SIGKILL)
        for pid, sig in kill_calls
    )
    entries = _read_jsonl(log)
    primary_entries = [entry for entry in entries if entry["argv"] != []]
    reactivations = [entry for entry in entries if entry["argv"] == []]
    assert len(primary_entries) == 1
    assert primary_entries[0]["argv"] == [
        "--ozone-platform=wayland",
        "--password-store=kwallet6",
    ]
    assert primary_entries[0]["display"] == ":0"
    assert len(reactivations) == 1
    assert reactivations[0]["argv"] == []
    assert reactivations[0]["display"] is None


class _FakeVsockSocket:
    def __init__(self, real: socket.socket) -> None:
        self._real = real
        self.connect_calls: list[object] = []

    def connect(self, address: object) -> None:
        self.connect_calls.append(address)

    def fileno(self) -> int:
        return self._real.fileno()

    def recv(self, size: int) -> bytes:
        return self._real.recv(size)

    def send(self, data: object, flags: int = 0) -> int:
        return self._real.send(data, flags)

    def shutdown(self, how: int) -> None:
        self._real.shutdown(how)

    def close(self) -> None:
        self._real.close()


def test_unix_to_vsock_bridge_accepts_concurrent_connections(tmp_path):
    runtime_dir = tmp_path / "run"
    pairs: list[tuple[socket.socket, socket.socket]] = []
    created: list[_FakeVsockSocket] = []

    def fake_vsock_factory() -> _FakeVsockSocket:
        local, peer = socket.socketpair()
        local.settimeout(2.0)
        peer.settimeout(2.0)
        pairs.append((local, peer))
        fake = _FakeVsockSocket(local)
        created.append(fake)
        return fake

    bridge = wrapper._start_unix_to_vsock_bridge(
        runtime_dir,
        5100,
        vsock_socket_factory=fake_vsock_factory,
    )
    clients: list[socket.socket] = []
    try:
        client1 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client1.settimeout(2.0)
        clients.append(client1)
        client1.connect(str(bridge.sock_path))
        deadline = time.monotonic() + 2.0
        while len(created) < 1 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(created) == 1
        assert created[0].connect_calls == [(VMADDR_CID_HOST, 5100)]
        client1.sendall(b"from-client-1")
        _, peer1 = pairs[0]
        assert peer1.recv(64) == b"from-client-1"
        peer1.sendall(b"to-client-1")
        assert client1.recv(64) == b"to-client-1"

        client2 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client2.settimeout(2.0)
        clients.append(client2)
        client2.connect(str(bridge.sock_path))
        deadline = time.monotonic() + 2.0
        while len(created) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(created) == 2
        client2.sendall(b"from-client-2")
        _, peer2 = pairs[1]
        assert peer2.recv(64) == b"from-client-2"
        peer2.sendall(b"to-client-2")
        assert client2.recv(64) == b"to-client-2"

        client1.sendall(b"still-open")
        assert peer1.recv(64) == b"still-open"

        close_started = time.monotonic()
        bridge.close()
        assert time.monotonic() - close_started < 2.0
        assert not bridge.sock_path.exists()
    finally:
        bridge.close()
        for sock in clients:
            with contextlib.suppress(OSError):
                sock.close()
        for _local, peer in pairs:
            with contextlib.suppress(OSError):
                peer.close()


def test_outer_vsock_waypipe_uses_valid_socket_spec(monkeypatch, tmp_path):
    _prepare_wrapper_env(monkeypatch, tmp_path)
    captured: list[list[str]] = []

    class _FakeProc:
        def wait(self) -> int:
            return 0

    def fake_popen(args, **kwargs):
        captured.append(list(args))
        return _FakeProc()

    monkeypatch.setattr(
        wrapper, "_waypipe_supports_vsock", lambda waypipe_bin="waypipe": True
    )
    monkeypatch.setattr(wrapper.subprocess, "Popen", fake_popen)

    rc = wrapper.run_guest_wrapper(
        cmd=["/usr/bin/antigravity", "%U"],
        vsock_port=5123,
        compression="none",
        no_gpu=True,
        expect_tray=False,
        enable_portal_routing=False,
        enable_singleton_takeover=False,
        vulkan_use_lvp=False,
        guest_locale="C.UTF-8",
        debug=False,
    )
    assert rc == 0
    assert len(captured) == 1
    args = captured[0]
    vsock_index = args.index("--vsock")
    assert args[vsock_index + 1] == "-s"
    spec = args[vsock_index + 2]
    # waypipe --vsock expects `[[s]CID:]port`; a bare port targets host CID 2.
    assert spec == "5123"
    assert not spec.startswith("s")
    assert "server" in args
    assert args[-2:] == ["/usr/bin/antigravity", "%U"]


def test_outer_vsock_spec_accepted_by_real_waypipe(monkeypatch, tmp_path):
    waypipe = shutil.which("waypipe")
    if waypipe is None:
        pytest.skip("waypipe not installed")
    probe = subprocess.run(
        [waypipe, "--help"], capture_output=True, text=True, check=False
    )
    if "--vsock" not in (probe.stdout or ""):
        pytest.skip("installed waypipe lacks --vsock")
    runtime_dir = tmp_path / "run"
    runtime_dir.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    res = subprocess.run(
        [
            waypipe,
            "--vsock",
            "-s",
            "5199",
            "-c",
            "none",
            "--no-gpu",
            "server",
            "--",
            "/bin/true",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert "VSOCK spec should have format" not in (res.stdout + res.stderr)
