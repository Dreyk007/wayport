# SPDX-License-Identifier: GPL-3.0-or-later
"""Host and guest systemd user unit rendering and management helpers."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from wayport import resolve_compiled_binary_path
from wayport.config import HostPaths, RuntimeConfig, resolve_host_paths
from wayport.constants import (
    GUEST_BIN_DIR,
    TRAY_RECONNECT_DELAY_SEC,
    VSOCK_TRAY_PORT,
)


def resolve_host_wayport_cmd() -> list[str]:
    """Returns the host command vector invoking `wayport` for systemd units and launchers."""
    if (compiled_bin := resolve_compiled_binary_path()) is not None:
        return [str(compiled_bin)]
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0:
        candidate = Path(argv0)
        try:
            if (
                candidate.name == "wayport"
                and candidate.is_file()
                and os.access(candidate, os.X_OK)
            ):
                return [str(candidate.resolve())]
        except OSError:
            pass
    return [sys.executable, "-m", "wayport"]


def render_host_tray_service_unit(
    cfg: RuntimeConfig,
    *,
    wayport_cmd: Sequence[str] | None = None,
) -> str:
    """Renders the per-VM host tray bridge systemd user unit."""
    cmd = list(wayport_cmd) if wayport_cmd is not None else resolve_host_wayport_cmd()
    exec_start = shlex.join([*cmd, "tray-daemon", *cfg.cli_target_args()])
    return (
        "[Unit]\n"
        f"Description=wayport System Tray & Notification Bridge ({cfg.vm_label}, mode={cfg.mode})\n"
        "After=graphical-session.target\n"
        "PartOf=graphical-session.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        f"ExecStart={exec_start}\n"
        "TimeoutStopSec=5\n"
        "Restart=always\n"
        f"RestartSec={int(TRAY_RECONNECT_DELAY_SEC)}\n\n"
        "[Install]\n"
        "WantedBy=graphical-session.target\n"
    )


def _guest_bin_dir_for_systemd(guest_bin_dir: str) -> str:
    raw = (guest_bin_dir or "").strip() or GUEST_BIN_DIR
    if raw == "~":
        return "%h"
    if raw.startswith("~/"):
        rest = raw[2:].strip("/")
        return f"%h/{rest}" if rest else "%h"
    return raw.rstrip("/") or "/"


def render_guest_daemon_service_unit(cfg: RuntimeConfig) -> str:
    """Renders `wayport-guest.service` using the configured `guest_bin_dir`."""
    base = _guest_bin_dir_for_systemd(cfg.guest_bin_dir)
    exe_path = f"{base}/wayport" if base != "/" else "/wayport"
    escaped = exe_path.replace("\\", "\\\\").replace('"', '\\"')
    return (
        "[Unit]\n"
        "Description=wayport Pure-VSOCK Guest Control Daemon\n"
        "Wants=dbus.socket\n"
        "After=dbus.socket\n\n"
        "[Service]\n"
        "Type=simple\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        f'ExecStart="{escaped}" guest daemon --control-port {cfg.vsock_control_port}\n'
        "TimeoutStopSec=5\n"
        "Restart=always\n"
        "RestartSec=2\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _extract_unit_vsock_tray_port(unit_text: str) -> int | None:
    """Returns the tray AF_VSOCK port used by a unit, or None for ssh-mode units."""
    if "mode=ssh" in unit_text or "--mode ssh" in unit_text or "--mode=ssh" in unit_text:
        return None
    match = re.search(r"--tray-port\s+(\d+)", unit_text)
    return int(match.group(1)) if match else VSOCK_TRAY_PORT


def find_conflicting_active_tray_service(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
    run_systemctl: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    """Returns another active tray unit bound to the same AF_VSOCK tray port, if any."""
    if cfg.mode not in ("hybrid", "vsock"):
        return None
    resolved_paths = paths if paths is not None else resolve_host_paths()
    unit_dir = resolved_paths.systemd_user_dir
    if not unit_dir.is_dir():
        return None
    if run_systemctl is None and not shutil.which("systemctl"):
        return None
    for unit_path in sorted(unit_dir.glob("wayport-tray-*.service")):
        if unit_path.name == cfg.systemd_service_name:
            continue
        try:
            unit_text = unit_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _extract_unit_vsock_tray_port(unit_text) != cfg.vsock_tray_port:
            continue
        try:
            if run_systemctl is not None:
                returncode = run_systemctl(
                    ["systemctl", "--user", "is-active", "--quiet", unit_path.name],
                    check=False,
                ).returncode
            else:
                returncode = subprocess.run(
                    ["systemctl", "--user", "is-active", "--quiet", unit_path.name],
                    check=False,
                ).returncode
        except OSError:
            continue
        if returncode == 0:
            return unit_path.name
    return None


def enable_tray_service(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
    run_systemctl: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Atomically writes the per-VM host tray unit and enables it unless its port is taken."""
    resolved_paths = paths if paths is not None else resolve_host_paths()
    resolved_paths.systemd_user_dir.mkdir(parents=True, exist_ok=True)
    unit_path = resolved_paths.systemd_user_dir / cfg.systemd_service_name
    tmp_path = unit_path.with_name(f".{unit_path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(render_host_tray_service_unit(cfg), encoding="utf-8")
    os.replace(tmp_path, unit_path)

    if run_systemctl is None and shutil.which("systemctl") is None:
        return False

    def _run_systemctl(args: list[str]) -> None:
        try:
            if run_systemctl is not None:
                run_systemctl(args, check=False)
            else:
                subprocess.run(args, check=False)
        except OSError:
            pass

    conflict = find_conflicting_active_tray_service(
        cfg, paths=resolved_paths, run_systemctl=run_systemctl
    )
    _run_systemctl(["systemctl", "--user", "daemon-reload"])
    if conflict is not None:
        print(
            f"[TRAY-WARN] Active tray service '{conflict}' already owns AF_VSOCK port "
            f"{cfg.vsock_tray_port}; wrote {cfg.systemd_service_name} without starting it "
            "(pass --tray-port <PORT> to run both concurrently).",
            file=sys.stderr,
        )
        return False
    _run_systemctl(["systemctl", "--user", "enable", "--now", cfg.systemd_service_name])
    _run_systemctl(["systemctl", "--user", "restart", cfg.systemd_service_name])
    return True


def ensure_tray_service_running(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
) -> None:
    """Ensures the host tray service is active without clobbering conflicting units."""
    resolved_paths = paths if paths is not None else resolve_host_paths()
    if not shutil.which("systemctl"):
        return
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", cfg.systemd_service_name],
            check=False,
        )
    except OSError:
        return
    if res.returncode == 0:
        return
    conflict = find_conflicting_active_tray_service(cfg, paths=resolved_paths)
    if conflict is not None:
        print(
            f"[TRAY-NOTE] Active tray service '{conflict}' already owns AF_VSOCK port "
            f"{cfg.vsock_tray_port}; skipping duplicate tray service creation "
            "(pass --tray-port <PORT> for a separate VM).",
            file=sys.stderr,
        )
        return
    enable_tray_service(cfg, paths=resolved_paths)


def disable_and_remove_tray_service(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
) -> None:
    """Disables and removes the per-VM host tray systemd user unit."""
    resolved_paths = paths if paths is not None else resolve_host_paths()
    service_path = resolved_paths.systemd_user_dir / cfg.systemd_service_name
    if not service_path.exists():
        return
    if shutil.which("systemctl"):
        with contextlib.suppress(OSError):
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", cfg.systemd_service_name],
                check=False,
            )
    try:
        service_path.unlink(missing_ok=True)
    except OSError:
        return
    print(f"[REMOVED] {service_path}")
