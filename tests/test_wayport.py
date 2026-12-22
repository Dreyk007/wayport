# SPDX-License-Identifier: GPL-3.0-or-later
"""v0.3.0 end-to-end integration, doctor, Nuitka build, and installer tests."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import platform
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

import wayport
from wayport import cli, get_build_id
from wayport.config import RuntimeConfig, build_runtime_config, resolve_host_paths
from wayport.constants import TransportError
from wayport.desktop import (
    exported_desktop_filename,
    find_icon_file,
    list_desktop_apps,
    read_desktop_file,
)
from wayport.guest import daemon
from wayport.guest import wrapper as guest_wrapper
from wayport.host import exporter as host_exporter
from wayport.host import systemd
from wayport.host.doctor import run_doctor
from wayport.host.exporter import install_local_guest_components
from wayport.protocol import (
    AppEntry,
    ExportBundleResponse,
    PingResponse,
    RunAppRequest,
    encode_jsonl,
)
from wayport.ssh import render_guest_wayport_wrapper
from wayport.stream_bridge import parse_waypipe_version
from wayport.transport.base import StreamingSession, TransportBackend
from wayport.transport.ssh_transport import SSHControlTransport
from wayport.transport.vsock_transport import VsockControlTransport

REPO_ROOT = Path(__file__).resolve().parent.parent
ROOT_WAYPORT = REPO_ROOT / "wayport"

_WAYPORT_ENV_VARS = (
    "WAYPORT_MODE",
    "WAYPORT_TARGET",
    "WAYPORT_CID",
    "WAYPORT_COMPRESSION",
    "WAYPORT_NO_GPU",
    "WAYPORT_MIMETYPES",
    "WAYPORT_DEBUG",
    "WAYPORT_CONTROL_PORT",
    "WAYPORT_TRAY_PORT",
    "WAYPORT_MASK_IDLE_INHIBIT",
    "WAYPORT_MASK_LEGACY_WAYPIPE_PROTOCOLS",
    "WAYPORT_CONFIG",
    "WAYPORT_AUTO_START_TRAY",
)


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch, tmp_path):
    for var in _WAYPORT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))


def _subprocess_env(home: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    home.mkdir(parents=True, exist_ok=True)
    runtime = home / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    python_bin_dir = str(Path(sys.executable).parent)
    path = os.pathsep.join([python_bin_dir, os.environ.get("PATH", "/usr/bin:/bin")])
    env = {
        "PATH": path,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(runtime),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }
    if extra:
        env.update(extra)
    return env


def _install_env(home: Path, *, extra_path: Path | None = None) -> dict[str, str]:
    path_parts = [str(extra_path)] if extra_path is not None else []
    path_parts.append(os.environ.get("PATH", "/usr/bin:/bin"))
    return {
        "PATH": os.pathsep.join(path_parts),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_RUNTIME_DIR": str(home / "runtime"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


# ------------------------------------------------------------------------------
# 1. Root ./wayport launcher & SIGPIPE safety
# ------------------------------------------------------------------------------


def test_root_wayport_launcher_version_and_config_json(tmp_path):
    assert wayport.__version__ == "0.3.0"
    env = _subprocess_env(tmp_path / "home")

    res = subprocess.run(
        [str(ROOT_WAYPORT), "--version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == f"wayport 0.3.0 (build {get_build_id()})"

    res = subprocess.run(
        [str(ROOT_WAYPORT), "config", "show", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["mode"] == "hybrid"
    assert "compression" in data
    assert "mimetypes" in data


def test_entrypoint_configures_sigpipe_ignore_never_sig_dfl(tmp_path):
    launcher_src = ROOT_WAYPORT.read_text(encoding="utf-8")
    assert "SIG_DFL" not in launcher_src
    main_src = (REPO_ROOT / "src" / "wayport" / "__main__.py").read_text(encoding="utf-8")
    assert "SIG_DFL" not in main_src
    assert "SIG_IGN" in main_src

    probe = (
        "import signal, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "import wayport.__main__ as entry\n"
        "signal.signal(signal.SIGPIPE, signal.SIG_DFL)\n"
        "def fake_main():\n"
        "    print('ignored=' + str(signal.getsignal(signal.SIGPIPE) == signal.SIG_IGN))\n"
        "    return 0\n"
        "entry.main = fake_main\n"
        "try:\n"
        "    entry.run_entrypoint()\n"
        "except SystemExit as exc:\n"
        "    raise SystemExit(exc.code)\n"
    )
    env = _subprocess_env(tmp_path / "home")
    res = subprocess.run(
        [sys.executable, "-c", probe, str(REPO_ROOT / "src")],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "ignored=True" in res.stdout


# ------------------------------------------------------------------------------
# 2. resolve_compiled_binary_path() and compiled-binary callers
# ------------------------------------------------------------------------------


def _make_outer_inner(tmp_path: Path) -> tuple[Path, Path]:
    outer = tmp_path / "bin" / "wayport"
    outer.parent.mkdir(parents=True, exist_ok=True)
    outer.write_bytes(b"\x7fELF" + b"O" * 128)
    inner = tmp_path / "cache" / "wayport" / "0.3.0" / "wayport.bin"
    inner.parent.mkdir(parents=True, exist_ok=True)
    inner.write_bytes(b"\x7fELF" + b"I" * 128)
    return outer, inner


def test_resolve_compiled_binary_path_source_returns_none():
    assert wayport.is_compiled_binary() is False
    assert wayport.resolve_compiled_binary_path() is None


def test_resolve_compiled_binary_path_prefers_outer_argv0(tmp_path, monkeypatch):
    outer, inner = _make_outer_inner(tmp_path)
    monkeypatch.setattr(wayport, "__compiled__", True, raising=False)
    monkeypatch.setattr(sys, "argv", [str(outer)])
    monkeypatch.setattr(sys, "executable", str(inner))
    assert wayport.is_compiled_binary() is True
    assert wayport.resolve_compiled_binary_path() == outer.resolve()


def test_resolve_compiled_binary_path_falls_back_to_executable(tmp_path, monkeypatch):
    _outer, inner = _make_outer_inner(tmp_path)
    monkeypatch.setattr(wayport, "__compiled__", True, raising=False)
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "missing-wayport")])
    monkeypatch.setattr(sys, "executable", str(inner))
    assert wayport.resolve_compiled_binary_path() == inner.resolve()


def test_resolve_compiled_binary_path_frozen_flag(tmp_path, monkeypatch):
    outer, _inner = _make_outer_inner(tmp_path)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", [str(outer)])
    assert wayport.is_compiled_binary() is True
    assert wayport.resolve_compiled_binary_path() == outer.resolve()


def test_resolve_compiled_binary_path_uses_which_for_bare_argv0(tmp_path, monkeypatch):
    on_path = tmp_path / "wayport-on-path"
    on_path.write_bytes(b"\x7fELF" + b"P" * 32)
    inner = tmp_path / "cache" / "wayport.bin"
    inner.parent.mkdir(parents=True)
    inner.write_bytes(b"\x7fELF" + b"I" * 32)
    monkeypatch.setattr(wayport, "__compiled__", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["wayport-standalone"])
    monkeypatch.setattr(sys, "executable", str(inner))
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **k: str(on_path) if name == "wayport-standalone" else None,
    )
    assert wayport.resolve_compiled_binary_path() == on_path.resolve()


def test_compute_build_id_hashes_outer_binary_when_compiled(tmp_path, monkeypatch):
    outer, inner = _make_outer_inner(tmp_path)
    monkeypatch.setattr(wayport, "__compiled__", True, raising=False)
    monkeypatch.setattr(sys, "argv", [str(outer)])
    monkeypatch.setattr(sys, "executable", str(inner))
    expected = hashlib.sha256(outer.read_bytes()).hexdigest()[:12]
    inner_digest = hashlib.sha256(inner.read_bytes()).hexdigest()[:12]
    assert wayport._compute_build_id() == expected
    assert wayport._compute_build_id() != inner_digest


def test_compiled_callers_use_outer_elf_path(tmp_path, monkeypatch):
    outer, _inner = _make_outer_inner(tmp_path)
    outer_bytes = outer.read_bytes()
    inner_bytes = _inner.read_bytes()

    monkeypatch.setattr(wayport, "__compiled__", True, raising=False)
    monkeypatch.setattr(sys, "argv", [str(outer)])
    monkeypatch.setattr(sys, "executable", str(_inner))

    assert systemd.resolve_host_wayport_cmd() == [str(outer.resolve())]
    assert daemon.self_wayport_cmd() == [str(outer.resolve())]
    assert guest_wrapper._resolve_self_wayport_cmd() == [str(outer.resolve())]

    host_home = tmp_path / "host-home"
    host_paths = resolve_host_paths(
        env={"HOME": str(host_home), "XDG_RUNTIME_DIR": str(tmp_path / "rt")},
        home=host_home,
        uid=1000,
    )
    cfg = build_runtime_config(
        mode="hybrid",
        vm_target="alice@vm",
        require_target=True,
        env={"HOME": str(host_home)},
    )
    captured: list[tuple[list[str], bytes | None]] = []

    def fake_run(cmd, *, input=None, capture_output=True, **kwargs):
        captured.append((list(cmd), input))
        if cmd[-1].strip() == "uname -m":
            return subprocess.CompletedProcess(cmd, 0, platform.machine().encode(), b"")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    transport = SSHControlTransport(cfg, paths=host_paths, run_fn=fake_run)
    transport._deploy_guest_binary()
    assert any(payload == outer_bytes for _cmd, payload in captured)
    assert all(payload != inner_bytes for _cmd, payload in captured)

    guest_home = tmp_path / "guest-home"
    guest_home.mkdir()
    monkeypatch.setenv("HOME", str(guest_home))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    guest_paths = resolve_host_paths(
        env={"HOME": str(guest_home), "XDG_RUNTIME_DIR": str(tmp_path / "grt")},
        home=guest_home,
        uid=1000,
    )
    guest_cfg = build_runtime_config(
        mode="vsock",
        vsock_cid=3,
        require_target=False,
        env={"HOME": str(guest_home)},
    )
    install_local_guest_components(guest_cfg, paths=guest_paths)
    installed = guest_home / ".local" / "bin" / "wayport"
    assert installed.read_bytes() == outer_bytes
    assert installed.stat().st_mode & stat.S_IXUSR


def test_install_local_guest_components_skips_self_copy(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    outer = bin_dir / "wayport"
    payload = b"\x7fELF installed binary payload"
    outer.write_bytes(payload)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(wayport, "__compiled__", True, raising=False)
    monkeypatch.setattr(sys, "argv", [str(outer)])
    monkeypatch.setattr(sys, "executable", str(tmp_path / "cache" / "wayport.bin"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    paths = resolve_host_paths(
        env={"HOME": str(home), "XDG_RUNTIME_DIR": str(tmp_path / "rt")},
        home=home,
        uid=1000,
    )
    cfg = build_runtime_config(
        mode="vsock",
        vsock_cid=3,
        require_target=False,
        env={"HOME": str(home)},
    )
    inode_before = outer.stat().st_ino
    install_local_guest_components(cfg, paths=paths)
    assert outer.stat().st_ino == inode_before
    assert outer.read_bytes() == payload


# ------------------------------------------------------------------------------
# 3. wayport doctor (src/wayport/host/doctor.py)
# ------------------------------------------------------------------------------


class _FakeTransport(TransportBackend):
    def __init__(
        self,
        *,
        ping: PingResponse | None = None,
        health: tuple[bool, str] = (True, "reachable"),
        expected_cid: int | None = None,
        health_error: Exception | None = None,
        ping_error: Exception | None = None,
    ) -> None:
        self._ping = ping
        self._health = health
        self._expected_cid = expected_cid
        self._health_error = health_error
        self._ping_error = ping_error

    def ping(self, *, ensure_deployed: bool = True) -> PingResponse:
        return self.ensure_guest_ready()

    def ensure_guest_ready(self) -> PingResponse:
        if self._ping_error is not None:
            raise self._ping_error
        if self._ping is None:
            raise TransportError("no ping configured")
        return self._ping

    def resolve_expected_vsock_cid(self) -> int:
        if self._expected_cid is None:
            raise TransportError("expected CID unavailable")
        return self._expected_cid

    def remote_wayport_command(self) -> list[str]:
        return ["wayport"]

    def list_apps(self) -> list[AppEntry]:
        return []

    def get_desktop(self, app_id: str) -> str:
        raise TransportError("not used in doctor tests")

    def get_icon(self, icon_name: str) -> tuple[str, bytes] | None:
        return None

    def export_bundle(self, app_ids: Sequence[str]) -> ExportBundleResponse:
        return ExportBundleResponse()

    def start_app_session(self, req: RunAppRequest) -> StreamingSession:
        raise TransportError("not used in doctor tests")

    def start_tray_session(
        self,
        *,
        vsock_port: int | None,
        stdio: bool = False,
        debug: bool = False,
    ) -> StreamingSession:
        raise TransportError("not used in doctor tests")

    def install_guest_service(self, *, local: bool = False) -> None:
        return None

    def check_health(self) -> tuple[bool, str]:
        if self._health_error is not None:
            raise self._health_error
        return self._health


def _healthy_ping(
    *,
    vsock_cid: int | None = 3,
    build_id: str | None = None,
) -> PingResponse:
    return PingResponse(
        ok=True,
        version="0.3.0",
        build_id=build_id if build_id is not None else get_build_id(),
        arch=platform.machine(),
        uid=1000,
        runtime_dir="/run/user/1000",
        vsock_cid=vsock_cid,
        capabilities=["export_bundle"],
    )


def _doctor_cfg(
    tmp_path: Path,
    *,
    mode: str = "hybrid",
    vm_target: str | None = None,
    vsock_cid: int | None = None,
) -> RuntimeConfig:
    return build_runtime_config(
        mode=mode,
        vm_target=vm_target,
        vsock_cid=vsock_cid,
        require_target=False,
        env={"HOME": str(tmp_path / "home")},
    )


def _patch_doctor_host(
    monkeypatch,
    *,
    waypipe_present: bool = True,
    waypipe_version: str = "waypipe 0.11.2",
    ssh_present: bool = True,
    systemctl_present: bool = True,
    vhost_exists: bool = True,
    vhost_rw: bool = True,
) -> None:
    real_which = shutil.which
    which_map: dict[str, str] = {}
    if waypipe_present:
        which_map["waypipe"] = "/usr/bin/waypipe"
    if ssh_present:
        which_map["ssh"] = "/usr/bin/ssh"
    if systemctl_present:
        which_map["systemctl"] = "/usr/bin/systemctl"

    def fake_which(name, *args, **kwargs):
        if name in ("waypipe", "ssh", "systemctl"):
            return which_map.get(name)
        return real_which(name, *args, **kwargs)

    monkeypatch.setattr(shutil, "which", fake_which)

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        argv = list(cmd)
        if argv and argv[0] == "/usr/bin/waypipe" and "--version" in argv:
            return subprocess.CompletedProcess(
                argv, 0, stdout=waypipe_version + "\n", stderr=""
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    real_exists = Path.exists

    def fake_exists(self):
        if str(self) == "/dev/vhost-vsock":
            return vhost_exists
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)

    real_access = os.access

    def fake_access(path, mode, *args, **kwargs):
        if str(path) == "/dev/vhost-vsock":
            if not vhost_exists:
                return False
            return vhost_rw
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", fake_access)


def _ssh_doctor_transport(
    tmp_path: Path,
    *,
    mode: str,
    guest_waypipe_version: str,
    guest_waypipe_help: str,
) -> SSHControlTransport:
    cfg = _doctor_cfg(tmp_path, mode=mode, vm_target="alice@vm")
    ping = _healthy_ping(vsock_cid=3)
    paths = resolve_host_paths(
        env={"HOME": str(tmp_path / "host-home"), "XDG_RUNTIME_DIR": str(tmp_path / "rt")},
        home=tmp_path / "host-home",
        uid=1000,
    )
    machine = platform.machine()

    def run_fn(cmd, *, input=None, capture_output=True, **kwargs):
        remote = cmd[-1]
        if remote.strip() == "uname -m":
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{machine}\n".encode(), stderr=b"")
        if "command -v waypipe && uname -m" in remote:
            stdout = f"/usr/bin/waypipe\n{machine}\n".encode()
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b"")
        if "waypipe --help" in remote:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=guest_waypipe_help.encode(), stderr=b""
            )
        if "waypipe --version" in remote:
            stdout = f"/usr/bin/waypipe\n{guest_waypipe_version}\n".encode()
            return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=b"")
        if input and b'"op":"ping"' in input:
            return subprocess.CompletedProcess(cmd, 0, stdout=encode_jsonl(ping), stderr=b"")
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    return SSHControlTransport(cfg, paths=paths, run_fn=run_fn)


def test_parse_waypipe_version_helper():
    assert parse_waypipe_version("waypipe 0.8.6\n") == (0, 8, 6)
    assert parse_waypipe_version("waypipe 0.11.2\nfeatures:") == (0, 11, 2)
    assert parse_waypipe_version("waypipe 1.2") == (1, 2)
    assert parse_waypipe_version("unknown") is None


@pytest.mark.parametrize("mode", ["hybrid", "vsock", "ssh"])
def test_doctor_without_target_warns_and_is_ready(monkeypatch, tmp_path, mode):
    _patch_doctor_host(monkeypatch)
    cfg = _doctor_cfg(tmp_path, mode=mode)
    buf = io.StringIO()
    rc = run_doctor(cfg, out=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "Result: READY" in output
    assert f"wayport 0.3.0 (build {get_build_id()}) doctor" in output
    assert f"mode={mode}" in output
    assert "[WARN] Wayland session" in output
    assert "[WARN] Target connectivity" in output
    assert "skipped (pass --target or --cid, or set default_target in config.toml)" in output


def test_doctor_missing_host_waypipe_fails(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch, waypipe_present=False)
    cfg = _doctor_cfg(tmp_path, mode="ssh")
    buf = io.StringIO()
    rc = run_doctor(cfg, out=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "[FAIL] Host waypipe" in output
    assert "Result: ISSUES DETECTED" in output


def test_doctor_healthy_vsock_with_fake_transport(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    cfg = _doctor_cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = _FakeTransport(
        ping=_healthy_ping(vsock_cid=3),
        health=(True, "VSOCK guest daemon reachable"),
        expected_cid=3,
    )
    buf = io.StringIO()
    rc = run_doctor(cfg, transport=transport, out=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "Result: READY" in output
    assert "[OK  ] Guest health (cid-3)" in output
    assert "matches host" in output
    assert "[OK  ] Guest VSOCK CID" in output
    assert "3 (guest /dev/vsock)" in output


def test_doctor_healthy_hybrid_with_fake_transport(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    cfg = _doctor_cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    transport = _FakeTransport(
        ping=_healthy_ping(vsock_cid=4),
        health=(True, "SSH reachable"),
        expected_cid=4,
    )
    buf = io.StringIO()
    rc = run_doctor(cfg, transport=transport, out=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "Result: READY" in output
    assert "[OK  ] Guest health (vm)" in output
    assert "Guest control plane (vm)" in output
    assert "4 (guest /dev/vsock)" in output


@pytest.mark.parametrize(
    ("vhost_exists", "vhost_rw", "needle"),
    [
        (False, False, "vhost_vsock"),
        (True, False, "readable/writable"),
    ],
)
def test_doctor_vhost_vsock_failures(monkeypatch, tmp_path, vhost_exists, vhost_rw, needle):
    _patch_doctor_host(monkeypatch, vhost_exists=vhost_exists, vhost_rw=vhost_rw)
    cfg = _doctor_cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = _FakeTransport(ping=_healthy_ping(vsock_cid=3), expected_cid=3)
    buf = io.StringIO()
    rc = run_doctor(cfg, transport=transport, out=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "[FAIL] Host /dev/vhost-vsock" in output
    assert needle in output
    assert "Result: ISSUES DETECTED" in output


def test_doctor_hybrid_guest_missing_vsock_cid(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    cfg = _doctor_cfg(tmp_path, mode="hybrid", vm_target="alice@vm")
    transport = _FakeTransport(ping=_healthy_ping(vsock_cid=None), expected_cid=None)
    buf = io.StringIO()
    rc = run_doctor(cfg, transport=transport, out=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "[FAIL] Guest VSOCK CID" in output
    assert "/dev/vsock missing inside guest VM" in output
    assert "Virtio VSOCK" in output
    assert "Result: ISSUES DETECTED" in output


def test_doctor_build_id_mismatch_warns_but_stays_ready(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    cfg = _doctor_cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = _FakeTransport(
        ping=_healthy_ping(vsock_cid=3, build_id="deadbeef0000"),
        expected_cid=3,
    )
    buf = io.StringIO()
    rc = run_doctor(cfg, transport=transport, out=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "[WARN] Guest build_id" in output
    assert "deadbeef0000" in output
    assert "Result: READY" in output


def test_doctor_transport_error_reports_fail_without_traceback(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    cfg = _doctor_cfg(tmp_path, mode="vsock", vsock_cid=3)
    transport = _FakeTransport(
        health_error=TransportError("cannot connect to vsock"),
        ping_error=TransportError("guest ping failed"),
    )
    buf = io.StringIO()
    rc = run_doctor(cfg, transport=transport, out=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "cannot connect to vsock" in output
    assert "guest ping failed" in output
    assert "Result: ISSUES DETECTED" in output


def test_doctor_hybrid_flags_legacy_guest_waypipe(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    active = _ssh_doctor_transport(
        tmp_path,
        mode="hybrid",
        guest_waypipe_version="waypipe 0.8.6",
        guest_waypipe_help="usage: waypipe [OPTION...] -s SOCKET client\n",
    )
    buf = io.StringIO()
    rc = run_doctor(active.cfg, transport=active, out=buf)
    output = buf.getvalue()
    assert rc == 1
    assert "[FAIL] Guest waypipe" in output
    assert "0.8.6" in output
    assert "--vsock" in output
    assert "Result: ISSUES DETECTED" in output


def test_doctor_hybrid_accepts_modern_guest_waypipe(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    active = _ssh_doctor_transport(
        tmp_path,
        mode="hybrid",
        guest_waypipe_version="waypipe 0.11.2",
        guest_waypipe_help="usage: waypipe --vsock server\n",
    )
    buf = io.StringIO()
    rc = run_doctor(active.cfg, transport=active, out=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "[OK  ] Guest waypipe" in output
    assert "supports --vsock" in output
    assert "Result: READY" in output


def test_doctor_ssh_accepts_legacy_guest_waypipe(monkeypatch, tmp_path):
    _patch_doctor_host(monkeypatch)
    active = _ssh_doctor_transport(
        tmp_path,
        mode="ssh",
        guest_waypipe_version="waypipe 0.8.6",
        guest_waypipe_help="usage: waypipe [OPTION...] -s SOCKET client\n",
    )
    buf = io.StringIO()
    rc = run_doctor(active.cfg, transport=active, out=buf)
    output = buf.getvalue()
    assert rc == 0
    assert "[OK  ] Guest waypipe" in output
    assert "0.8.6" in output
    assert "Result: READY" in output


def test_doctor_cli_invocation_ssh_mode(monkeypatch, capsys):
    _patch_doctor_host(monkeypatch)
    rc = cli.main(["doctor", "--mode", "ssh"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "wayport 0.3.0 (build " in captured.out
    assert "[WARN] Target connectivity" in captured.out
    assert "Result: READY" in captured.out


# ------------------------------------------------------------------------------
# 4. End-to-end control plane & CLI workflow (cli.main <-> guest.daemon)
# ------------------------------------------------------------------------------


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


def test_e2e_cli_control_plane_list_export_remove(tmp_path, monkeypatch, capsys):
    guest_apps_dir = tmp_path / "guest-apps"
    guest_icons_dir = tmp_path / "guest-icons"
    guest_apps_dir.mkdir()
    guest_icons_dir.mkdir()
    (guest_apps_dir / "demo.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Demo App\n"
        "Exec=/usr/bin/demo %U\n"
        "Icon=demo-icon\n"
        "MimeType=text/plain;x-scheme-handler/demo-custom;x-scheme-handler/http;\n",
        encoding="utf-8",
    )
    (guest_apps_dir / "other.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Other App\nExec=/usr/bin/other\n",
        encoding="utf-8",
    )
    (guest_icons_dir / "demo-icon.svg").write_bytes(b"<svg>demo-icon</svg>")

    monkeypatch.setattr(
        daemon, "list_desktop_apps", lambda: list_desktop_apps([guest_apps_dir])
    )
    monkeypatch.setattr(
        daemon,
        "read_desktop_file",
        lambda app_id: read_desktop_file(app_id, [guest_apps_dir]),
    )
    monkeypatch.setattr(
        daemon,
        "find_icon_file",
        lambda icon_name: find_icon_file(icon_name, [guest_icons_dir]),
    )
    monkeypatch.setattr(daemon, "query_local_vsock_cid", lambda *_a, **_k: 3)

    host_home = tmp_path / "home"
    host_home.mkdir(parents=True, exist_ok=True)
    host_paths = resolve_host_paths(
        env={"HOME": str(host_home), "XDG_RUNTIME_DIR": str(tmp_path / "runtime")},
        home=host_home,
        uid=1000,
    )
    host_paths.runtime_dir.mkdir(parents=True, exist_ok=True)

    def fake_create_transport(cfg, *, paths=None):
        return VsockControlTransport(cfg, paths=paths, connect_fn=_serving_connect_fn())

    monkeypatch.setattr(host_exporter, "create_control_transport", fake_create_transport)
    monkeypatch.setattr(
        host_exporter, "_refresh_host_desktop_cache", lambda apps_dir: None
    )

    systemctl_calls: list[list[str]] = []

    def fake_systemctl(args, check=False):
        systemctl_calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    real_enable = systemd.enable_tray_service

    def enable_with_fake_systemctl(cfg, *, paths=None):
        return real_enable(cfg, paths=paths, run_systemctl=fake_systemctl)

    monkeypatch.setattr(
        host_exporter, "enable_tray_service", enable_with_fake_systemctl
    )
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *a, **k: None
        if name == "systemctl"
        else real_which(name, *a, **k),
    )

    expected_cfg = build_runtime_config(
        mode="vsock",
        vsock_cid=3,
        mimetypes="custom-schemes",
        env={"HOME": str(host_home)},
    )

    assert cli.main(["--mode", "vsock", "--cid", "3", "list"]) == 0
    list_out = capsys.readouterr().out
    assert "demo" in list_out
    assert "Demo App" in list_out
    assert "other" in list_out

    assert (
        cli.main([
            "--mode",
            "vsock",
            "--cid",
            "3",
            "export",
            "--mimetypes",
            "custom-schemes",
            "demo",
            "other",
        ])
        == 0
    )
    export_out = capsys.readouterr().out
    assert "[OK] Exported 'demo'" in export_out
    assert "[OK] Exported 'other'" in export_out
    assert "wayport-tray-cid-3.service" in export_out

    demo_desktop = host_paths.apps_dir / exported_desktop_filename(expected_cfg, "demo")
    other_desktop = host_paths.apps_dir / exported_desktop_filename(expected_cfg, "other")
    assert demo_desktop.is_file()
    assert other_desktop.is_file()

    demo_content = demo_desktop.read_text(encoding="utf-8")
    assert "X-Wayport-Managed=true" in demo_content
    assert "X-Wayport-App-Id=demo" in demo_content
    assert "X-Wayport-Target=vsock:cid-3:5000" in demo_content
    assert "MimeType=x-scheme-handler/demo-custom;" in demo_content
    assert "text/plain" not in demo_content
    assert "x-scheme-handler/http" not in demo_content
    assert "Exec=" in demo_content and "run" in demo_content and "wayport" in demo_content

    icon_files = list(host_paths.icons_dir.glob("*-demo.svg"))
    assert len(icon_files) == 1
    assert icon_files[0].read_bytes() == b"<svg>demo-icon</svg>"
    assert f"Icon={icon_files[0]}" in demo_content

    other_content = other_desktop.read_text(encoding="utf-8")
    assert "X-Wayport-App-Id=other" in other_content
    assert "MimeType=" not in other_content

    unit_path = host_paths.systemd_user_dir / "wayport-tray-cid-3.service"
    assert unit_path.is_file()
    unit_text = unit_path.read_text(encoding="utf-8")
    assert "tray-daemon" in unit_text
    assert "wayport-tray-cid-3.service" not in unit_text
    assert any("enable" in call for call in systemctl_calls)

    assert cli.main(["--mode", "vsock", "--cid", "3", "remove", "--all"]) == 0
    remove_out = capsys.readouterr().out
    assert "[REMOVED]" in remove_out
    assert not demo_desktop.exists()
    assert not other_desktop.exists()
    assert not icon_files[0].exists()
    assert not unit_path.exists()
    assert not list(host_paths.icons_dir.glob("*-demo.svg"))


# ------------------------------------------------------------------------------
# 5. install.sh & shellcheck integration tests
# ------------------------------------------------------------------------------


def test_shellcheck_install_sh_and_guest_wrapper():
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck not installed")
    install_res = subprocess.run(
        [shellcheck, str(REPO_ROOT / "install.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert install_res.returncode == 0, install_res.stdout + install_res.stderr

    wrapper = render_guest_wayport_wrapper()
    wrapper_res = subprocess.run(
        [shellcheck, "-s", "sh", "-"],
        input=wrapper,
        capture_output=True,
        text=True,
        check=False,
    )
    assert wrapper_res.returncode == 0, wrapper_res.stdout + wrapper_res.stderr


def test_install_sh_host_with_fake_elf_installs_atomically(tmp_path):
    release_dir = tmp_path / "release"
    (release_dir / "dist").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "install.sh", release_dir / "install.sh")
    fake_elf = b"\x7fELF\x02\x01\x01\x00" + b"wayport-fake-elf-binary" * 8
    (release_dir / "dist" / "wayport").write_bytes(fake_elf)

    home = tmp_path / "home"
    res = subprocess.run(
        ["bash", str(release_dir / "install.sh"), "--host"],
        capture_output=True,
        text=True,
        env=_install_env(home),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    installed = home / ".local" / "bin" / "wayport"
    assert installed.is_file()
    assert installed.read_bytes() == fake_elf
    assert installed.stat().st_mode & stat.S_IXUSR
    assert not list((home / ".local" / "bin").glob(".wayport.tmp.*"))
    assert "dist/wayport ELF" in res.stdout


def test_install_sh_binary_option_installs_custom_elf(tmp_path):
    custom = tmp_path / "wayport-linux-x86_64"
    payload = b"\x7fELF" + b"custom-release-binary" * 4
    custom.write_bytes(payload)
    home = tmp_path / "home"
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--host", "--binary", str(custom)],
        capture_output=True,
        text=True,
        env=_install_env(home),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    installed = home / ".local" / "bin" / "wayport"
    assert installed.read_bytes() == payload
    assert installed.stat().st_mode & stat.S_IXUSR


def test_install_sh_binary_rejects_non_elf_file(tmp_path):
    non_elf = tmp_path / "wayport-download.html"
    non_elf.write_text("<!DOCTYPE html><html>404 Not Found</html>\n", encoding="utf-8")
    home = tmp_path / "home"
    installed = home / ".local" / "bin" / "wayport"
    installed.parent.mkdir(parents=True)
    installed.write_bytes(b"\x7fELF existing-binary-sentinel")

    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--host", "--binary", str(non_elf)],
        capture_output=True,
        text=True,
        env=_install_env(home),
        timeout=60,
        check=False,
    )
    assert res.returncode != 0
    assert f"Not a valid ELF binary: {non_elf}" in res.stderr
    assert installed.read_bytes() == b"\x7fELF existing-binary-sentinel"


def test_install_sh_host_rejects_missing_binary_argument(tmp_path):
    home = tmp_path / "home"
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--binary", str(tmp_path / "missing")],
        capture_output=True,
        text=True,
        env=_install_env(home),
        timeout=60,
        check=False,
    )
    assert res.returncode != 0
    assert "Binary not found" in res.stderr


def test_install_sh_source_checkout_writes_launcher(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "src" / "wayport").mkdir(parents=True)
    (checkout / "src" / "wayport" / "__init__.py").write_text("", encoding="utf-8")
    (checkout / "pyproject.toml").write_text(
        '[project]\nname = "wayport"\nversion = "0.3.0"\n', encoding="utf-8"
    )
    (checkout / "wayport").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    venv_bin = checkout / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_wayport = venv_bin / "wayport"
    fake_wayport.write_text(
        '#!/bin/sh\nprintf "fake-venv-wayport:%s\\n" "$*"\n', encoding="utf-8"
    )
    fake_wayport.chmod(0o755)
    shutil.copy2(REPO_ROOT / "install.sh", checkout / "install.sh")

    home = tmp_path / "home"
    res = subprocess.run(
        ["bash", str(checkout / "install.sh"), "--host"],
        capture_output=True,
        text=True,
        env=_install_env(home),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    installed = home / ".local" / "bin" / "wayport"
    launcher_text = installed.read_text(encoding="utf-8")
    assert launcher_text.startswith("#!/bin/sh\n")
    assert f'exec "{fake_wayport}" "$@"' in launcher_text
    assert installed.stat().st_mode & stat.S_IXUSR

    run = subprocess.run(
        [str(installed), "config", "show"],
        capture_output=True,
        text=True,
        env=_install_env(home),
        timeout=60,
        check=False,
    )
    assert run.returncode == 0
    assert "fake-venv-wayport:config show" in run.stdout


def test_install_sh_uninstall_cleans_all_artifacts_and_restores_portals(tmp_path):
    home = tmp_path / "home"
    config_home = home / ".config"
    data_home = home / ".local" / "share"
    cache_home = home / ".cache"
    runtime_dir = home / "runtime"
    install_dir = home / ".local" / "bin"

    systemd_user_dir = config_home / "systemd" / "user"
    systemd_user_dir.mkdir(parents=True)
    (systemd_user_dir / "wayport-tray-vm.service").write_text("[Unit]\n", encoding="utf-8")
    (systemd_user_dir / "wayport-guest.service").write_text("[Unit]\n", encoding="utf-8")
    dropin_dir = systemd_user_dir / "xdg-desktop-portal.service.d"
    dropin_dir.mkdir()
    (dropin_dir / "wayport.conf").write_text("[Service]\n", encoding="utf-8")
    kde_dropin_dir = systemd_user_dir / "plasma-xdg-desktop-portal-kde.service.d"
    kde_dropin_dir.mkdir()
    (kde_dropin_dir / "wayport.conf").write_text("[Service]\n", encoding="utf-8")

    install_dir.mkdir(parents=True)
    for name in (
        "wayport",
        "wayport-wrapper",
        "wayport-tray-agent",
        "wayport-daemon",
    ):
        (install_dir / name).write_bytes(b"\x7fELF fake")
    (install_dir / ".wayport-src").mkdir()
    (install_dir / ".wayport-src" / "module.py").write_text("", encoding="utf-8")

    venv_data_dir = data_home / "wayport" / "venv" / "bin"
    venv_data_dir.mkdir(parents=True)
    (venv_data_dir / "python3").write_text("", encoding="utf-8")
    icons_dir = data_home / "icons" / "wayport"
    icons_dir.mkdir(parents=True)
    (icons_dir / "icon.svg").write_text("<svg/>", encoding="utf-8")
    cache_dir = cache_home / "wayport" / "0.3.0"
    cache_dir.mkdir(parents=True)
    (cache_dir / "wayport.bin").write_text("", encoding="utf-8")

    apps_dir = data_home / "applications"
    apps_dir.mkdir(parents=True)
    (apps_dir / "wayport-cid-3-demo.desktop").write_text("[Desktop Entry]\n", encoding="utf-8")
    (apps_dir / "unrelated.desktop").write_text("[Desktop Entry]\n", encoding="utf-8")

    portal_dir = config_home / "xdg-desktop-portal"
    portal_dir.mkdir(parents=True)
    (portal_dir / "portals.conf").write_text(
        "# Managed by wayport\n[preferred]\n", encoding="utf-8"
    )
    (portal_dir / "portals.conf.wayport-bak").write_text(
        "[preferred]\ndefault=gtk\n", encoding="utf-8"
    )

    runtime_dir.mkdir(parents=True)
    wayland_host = runtime_dir / "wayland-host"
    wayland_host.symlink_to("/run/user/1000/wayland-0")
    cm_dir = runtime_dir / "wayport"
    cm_dir.mkdir()
    (cm_dir / "cm-abc.sock").write_text("", encoding="utf-8")
    (runtime_dir / "wayport-vsock-123.sock").write_text("", encoding="utf-8")
    (runtime_dir / "wayport-ssh-123.sock").write_text("", encoding="utf-8")
    (runtime_dir / "wayport-lease.stamp").write_text("", encoding="utf-8")
    (runtime_dir / "unrelated.sock").write_text("", encoding="utf-8")

    user_config = config_home / "wayport" / "config.toml"
    user_config.parent.mkdir(parents=True)
    user_config.write_text("[defaults]\nmode = \"ssh\"\n", encoding="utf-8")

    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_systemctl = fake_bin / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)
    fake_dbus_env = fake_bin / "dbus-update-activation-environment"
    fake_dbus_env.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_dbus_env.chmod(0o755)

    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--uninstall"],
        capture_output=True,
        text=True,
        env=_install_env(home, extra_path=fake_bin),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr

    assert not (systemd_user_dir / "wayport-tray-vm.service").exists()
    assert not (systemd_user_dir / "wayport-guest.service").exists()
    assert not (dropin_dir / "wayport.conf").exists()
    assert not dropin_dir.exists()
    assert not (kde_dropin_dir / "wayport.conf").exists()
    assert not kde_dropin_dir.exists()
    assert not (install_dir / "wayport").exists()
    assert not (install_dir / ".wayport-src").exists()
    for legacy in ("wayport-wrapper", "wayport-tray-agent", "wayport-daemon"):
        assert not (install_dir / legacy).exists()
    assert not (data_home / "wayport").exists()
    assert not icons_dir.exists()
    assert not (cache_home / "wayport").exists()
    assert not (apps_dir / "wayport-cid-3-demo.desktop").exists()
    assert (apps_dir / "unrelated.desktop").is_file()
    assert not (portal_dir / "portals.conf.wayport-bak").exists()
    assert (portal_dir / "portals.conf").read_text(encoding="utf-8") == (
        "[preferred]\ndefault=gtk\n"
    )
    assert not wayland_host.exists() and not wayland_host.is_symlink()
    assert not cm_dir.exists()
    assert not (runtime_dir / "wayport-vsock-123.sock").exists()
    assert not (runtime_dir / "wayport-ssh-123.sock").exists()
    assert not (runtime_dir / "wayport-lease.stamp").exists()
    assert (runtime_dir / "unrelated.sock").is_file()
    assert user_config.is_file()
    assert "Preserved user configuration at" in res.stdout
    assert "restored" in res.stdout.lower()


def _write_uninstall_fake_tools(
    bin_dir: Path,
    *,
    systemctl_log: Path,
    dbus_log: Path,
    show_env: Sequence[str],
) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    env_prints = "".join(f"printf '%s\\n' '{line}'\n" for line in show_env)
    systemctl = bin_dir / "systemctl"
    systemctl.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{systemctl_log}"\n'
        'if [ "$1" = "--user" ] && [ "$2" = "show-environment" ]; then\n'
        f"{env_prints}"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    dbus_env = bin_dir / "dbus-update-activation-environment"
    dbus_env.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{dbus_log}"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    dbus_env.chmod(0o755)


def test_install_sh_uninstall_removes_managed_portals_conf_without_backup(tmp_path):
    home = tmp_path / "home"
    portal_dir = home / ".config" / "xdg-desktop-portal"
    portal_dir.mkdir(parents=True)
    (portal_dir / "portals.conf").write_text(
        "# Managed by wayport — do not edit while sessions are active\n", encoding="utf-8"
    )
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_systemctl = fake_bin / "systemctl"
    fake_systemctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_systemctl.chmod(0o755)
    fake_dbus_env = fake_bin / "dbus-update-activation-environment"
    fake_dbus_env.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_dbus_env.chmod(0o755)
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--uninstall"],
        capture_output=True,
        text=True,
        env=_install_env(home, extra_path=fake_bin),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not (portal_dir / "portals.conf").exists()


def test_install_sh_uninstall_resets_guest_activation_env_headless(tmp_path):
    home = tmp_path / "home"
    runtime_dir = home / "runtime"
    runtime_dir.mkdir(parents=True)
    wayland_host = runtime_dir / "wayland-host"
    wayland_host.symlink_to("/run/user/1000/wayland-1")
    # A regular file at wayland-0 is not a live local compositor socket.
    (runtime_dir / "wayland-0").write_text("not a socket", encoding="utf-8")
    fake_bin = tmp_path / "fake-bin"
    systemctl_log = tmp_path / "systemctl.log"
    dbus_log = tmp_path / "dbus.log"
    _write_uninstall_fake_tools(
        fake_bin,
        systemctl_log=systemctl_log,
        dbus_log=dbus_log,
        show_env=("WAYLAND_DISPLAY=wayland-host",),
    )
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--uninstall"],
        capture_output=True,
        text=True,
        env=_install_env(home, extra_path=fake_bin),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert not wayland_host.is_symlink()
    systemctl_calls = [
        line.split()
        for line in systemctl_log.read_text(encoding="utf-8").splitlines()
        if line
    ]
    dbus_calls = [
        line.split()
        for line in dbus_log.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert [
        "--user",
        "unset-environment",
        "WAYLAND_DISPLAY",
        "XDG_SESSION_TYPE",
        "QT_QPA_PLATFORM",
        "QT_QPA_PLATFORMTHEME",
        "QT_WAYLAND_RECONNECT",
        "XDG_CURRENT_DESKTOP",
        "KDE_SESSION_VERSION",
    ] in systemctl_calls
    assert [
        "--user",
        "stop",
        "plasma-xdg-desktop-portal-kde.service",
        "xdg-desktop-portal.service",
    ] in systemctl_calls
    assert not any("try-restart" in call for call in systemctl_calls)
    assert dbus_calls == [["WAYLAND_DISPLAY=", "QT_QPA_PLATFORM=wayland;offscreen"]]
    assert "--systemd" not in dbus_calls[0]


def test_install_sh_uninstall_restores_local_wayland_desktop_env(tmp_path):
    home = tmp_path / "home"
    runtime_dir = home / "runtime"
    runtime_dir.mkdir(parents=True)
    wayland0 = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    wayland0.bind(str(runtime_dir / "wayland-0"))
    wayland0.listen(1)
    try:
        fake_bin = tmp_path / "fake-bin"
        systemctl_log = tmp_path / "systemctl.log"
        dbus_log = tmp_path / "dbus.log"
        _write_uninstall_fake_tools(
            fake_bin,
            systemctl_log=systemctl_log,
            dbus_log=dbus_log,
            show_env=("WAYLAND_DISPLAY=wayland-host",),
        )
        res = subprocess.run(
            ["bash", str(REPO_ROOT / "install.sh"), "--uninstall"],
            capture_output=True,
            text=True,
            env=_install_env(home, extra_path=fake_bin),
            timeout=60,
            check=False,
        )
        assert res.returncode == 0, res.stdout + res.stderr
        systemctl_calls = [
            line.split()
            for line in systemctl_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        dbus_calls = [
            line.split()
            for line in dbus_log.read_text(encoding="utf-8").splitlines()
            if line
        ]
        assert [
            "--user",
            "unset-environment",
            "QT_WAYLAND_RECONNECT",
        ] in systemctl_calls
        assert [
            "--user",
            "set-environment",
            "WAYLAND_DISPLAY=wayland-0",
            "QT_QPA_PLATFORM=wayland",
        ] in systemctl_calls
        assert [
            "--user",
            "try-restart",
            "plasma-xdg-desktop-portal-kde.service",
            "xdg-desktop-portal.service",
        ] in systemctl_calls
        assert not any("stop" in call for call in systemctl_calls)
        assert dbus_calls == [
            [
                "--systemd",
                "WAYLAND_DISPLAY=wayland-0",
                "QT_QPA_PLATFORM=wayland",
            ]
        ]
    finally:
        wayland0.close()


def test_install_sh_uninstall_skips_activation_env_reset_on_host_desktop(tmp_path):
    home = tmp_path / "home"
    runtime_dir = home / "runtime"
    runtime_dir.mkdir(parents=True)
    fake_bin = tmp_path / "fake-bin"
    systemctl_log = tmp_path / "systemctl.log"
    dbus_log = tmp_path / "dbus.log"
    _write_uninstall_fake_tools(
        fake_bin,
        systemctl_log=systemctl_log,
        dbus_log=dbus_log,
        show_env=("WAYLAND_DISPLAY=wayland-0",),
    )
    res = subprocess.run(
        ["bash", str(REPO_ROOT / "install.sh"), "--uninstall"],
        capture_output=True,
        text=True,
        env=_install_env(home, extra_path=fake_bin),
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    systemctl_calls = [
        line.split()
        for line in systemctl_log.read_text(encoding="utf-8").splitlines()
        if line
    ]
    assert systemctl_calls == [["--user", "show-environment"]]
    assert not dbus_log.exists() or dbus_log.read_text(encoding="utf-8") == ""


# ------------------------------------------------------------------------------
# 6. scripts/build_binary.py staging tests & optional dist/wayport smoke test
# ------------------------------------------------------------------------------


def _load_build_binary_module():
    script_path = REPO_ROOT / "scripts" / "build_binary.py"
    spec = importlib.util.spec_from_file_location("wayport_build_binary", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_build_binary_stage_injects_build_id_without_dirtying_src(tmp_path):
    build_binary = _load_build_binary_module()
    src_package = REPO_ROOT / "src" / "wayport"
    src_init = src_package / "__init__.py"
    original_init = src_init.read_text(encoding="utf-8")
    assert "_EMBEDDED_BUILD_ID: str | None = None" in original_init

    build_id = build_binary.compute_source_build_id(src_package)
    assert len(build_id) == 12
    assert all(ch in "0123456789abcdef" for ch in build_id)
    assert build_id == get_build_id()
    assert build_binary.read_source_version() == "0.3.0"

    build_dir = tmp_path / "nuitka-build"
    staged_src_dir = build_binary.stage_sources(src_package, build_dir, build_id)
    staged_init = staged_src_dir / "wayport" / "__init__.py"
    staged_content = staged_init.read_text(encoding="utf-8")
    assert f'_EMBEDDED_BUILD_ID: str | None = "{build_id}"' in staged_content
    assert "_EMBEDDED_BUILD_ID: str | None = None" not in staged_content
    assert src_init.read_text(encoding="utf-8") == original_init

    entry_path = build_binary.write_entrypoint(build_dir)
    entry_text = entry_path.read_text(encoding="utf-8")
    assert "from wayport.__main__ import run_entrypoint" in entry_text
    assert "run_entrypoint()" in entry_text

    stale_marker = staged_src_dir / "stale_marker.txt"
    stale_marker.write_text("stale", encoding="utf-8")
    build_binary.stage_sources(src_package, build_dir, build_id)
    assert not stale_marker.exists()
    assert (
        f'_EMBEDDED_BUILD_ID: str | None = "{build_id}"'
        in (staged_src_dir / "wayport" / "__init__.py").read_text(encoding="utf-8")
    )
    assert src_init.read_text(encoding="utf-8") == original_init

    missing_marker = tmp_path / "init_without_marker.py"
    missing_marker.write_text("# no placeholder here\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Marker line"):
        build_binary.inject_embedded_build_id(missing_marker, build_id)


def test_build_binary_command_includes_nuitka_deployment_flag(tmp_path):
    build_binary = _load_build_binary_module()
    cmd = build_binary._build_nuitka_command(
        python_bin=sys.executable,
        version="0.3.0",
        out_dir=tmp_path / "out",
        entry_path=tmp_path / "wayport_entry.py",
    )
    assert "--mode=onefile" in cmd
    assert cmd[cmd.index("--mode=onefile") + 1] == "--deployment"


def test_dist_wayport_binary_smoke(tmp_path):
    dist_binary = REPO_ROOT / "dist" / "wayport"
    if not dist_binary.is_file():
        pytest.skip("dist/wayport has not been built yet")
    with dist_binary.open("rb") as handle:
        assert handle.read(4) == b"\x7fELF"

    env = _subprocess_env(tmp_path / "home")
    version_res = subprocess.run(
        [str(dist_binary), "--version"],
        capture_output=True,
        text=True,
        env=env,
        timeout=180,
        check=False,
    )
    assert version_res.returncode == 0, version_res.stderr
    assert version_res.stdout.strip() == f"wayport 0.3.0 (build {get_build_id()})"

    ping_res = subprocess.run(
        [str(dist_binary), "guest", "daemon", "--oneshot"],
        input=b'{"op":"ping"}\n',
        capture_output=True,
        env=env,
        timeout=180,
        check=False,
    )
    assert ping_res.returncode == 0, ping_res.stderr.decode("utf-8", errors="replace")
    lines = [
        line
        for line in ping_res.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    assert lines
    payload = json.loads(lines[0])
    assert payload["ok"] is True
    assert payload["version"] == "0.3.0"
    assert payload["build_id"] == get_build_id()

    short_flags_res = subprocess.run(
        [str(dist_binary), "-m", "ssh", "-c", "zstd", "config", "show", "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert short_flags_res.returncode == 0, short_flags_res.stderr
    short_flags_data = json.loads(short_flags_res.stdout)
    assert short_flags_data["mode"] == "ssh"
    assert short_flags_data["compression"] == "zstd"

    wrapper_env = {**env, "WAYLAND_DISPLAY": "wayland-wayport-smoke"}
    wrapper_started = time.monotonic()
    wrapper_res = subprocess.run(
        [
            str(dist_binary),
            "guest",
            "wrapper",
            "--inner",
            "-c",
            "none",
            "--no-portal-routing",
            "--no-singleton-takeover",
            "--",
            "/bin/sh",
            "-c",
            "exit 42",
        ],
        capture_output=True,
        env=wrapper_env,
        timeout=30,
        check=False,
    )
    assert wrapper_res.returncode == 42, wrapper_res.stderr.decode("utf-8", errors="replace")
    assert time.monotonic() - wrapper_started < 30.0

    fast_exit_res = subprocess.run(
        [
            str(dist_binary),
            "guest",
            "wrapper",
            "--inner",
            "-c",
            "none",
            "--no-portal-routing",
            "--no-singleton-takeover",
            "--",
            "/bin/sh",
            "-c",
            "exit 0",
        ],
        capture_output=True,
        env=wrapper_env,
        timeout=30,
        check=False,
    )
    assert fast_exit_res.returncode == 0, fast_exit_res.stderr.decode(
        "utf-8", errors="replace"
    )
