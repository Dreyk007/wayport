# SPDX-License-Identifier: GPL-3.0-or-later
"""Host and guest readiness diagnostics (`wayport doctor`)."""

from __future__ import annotations

import importlib
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import TextIO

from wayport import (
    __version__,
    get_build_id,
    is_compiled_binary,
    resolve_compiled_binary_path,
)
from wayport.config import RuntimeConfig, resolve_config_path
from wayport.constants import ConfigError, TransportError
from wayport.protocol import PingResponse
from wayport.stream_bridge import parse_waypipe_version
from wayport.transport.base import TransportBackend, create_control_transport
from wayport.transport.ssh_transport import SSHControlTransport

SEPARATOR = "-" * 72
LEGACY_WAYPIPE_VERSION = (0, 10)


def _probe_host_waypipe() -> tuple[str | None, str, tuple[int, ...] | None]:
    waypipe_bin = shutil.which("waypipe")
    if not waypipe_bin:
        return None, "missing (install waypipe)", None
    try:
        result = subprocess.run(
            [waypipe_bin, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return waypipe_bin, f"{waypipe_bin} (failed to query version: {exc})", None
    output = result.stdout or ""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    detail = lines[0] if lines else waypipe_bin
    return waypipe_bin, detail, parse_waypipe_version(output)


def _wayland_session_status() -> tuple[bool, str]:
    wayland_display = os.environ.get("WAYLAND_DISPLAY", "").strip()
    if not wayland_display:
        return False, "WAYLAND_DISPLAY not set (headless or SSH terminal)"
    candidate = Path(wayland_display)
    if not candidate.is_absolute():
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", "").strip() or f"/run/user/{os.getuid()}"
        candidate = Path(runtime_dir) / wayland_display
    if candidate.exists():
        return True, str(candidate)
    return False, f"WAYLAND_DISPLAY={wayland_display} but socket not found at {candidate}"


def _probe_python_libraries() -> list[tuple[str, bool, str]]:
    checks = (
        ("msgspec", "Python msgspec"),
        ("dbus_fast", "Python dbus-fast"),
        ("PIL", "Python Pillow (PIL)"),
    )
    results: list[tuple[str, bool, str]] = []
    for module_name, label in checks:
        try:
            importlib.import_module(module_name)
        except Exception as exc:
            results.append((label, False, f"import failed: {exc}"))
        else:
            results.append((label, True, "installed"))
    return results


def _session_dbus_status() -> tuple[bool, str]:
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
    if not address:
        return False, "DBUS_SESSION_BUS_ADDRESS not set"
    first = address.split(";", 1)[0]
    if first.startswith("unix:path="):
        raw_path = first[len("unix:path="):].split(",", 1)[0]
        bus_path = Path(raw_path)
        if bus_path.exists():
            return True, str(bus_path)
        return False, f"{bus_path} (socket missing)"
    return True, address


def _vhost_vsock_status() -> tuple[bool, str]:
    vhost_dev = "/dev/vhost-vsock"
    if not Path(vhost_dev).exists():
        return False, "missing (run: sudo modprobe vhost_vsock)"
    if not os.access(vhost_dev, os.R_OK | os.W_OK):
        return (
            False,
            "present but not readable/writable (add user to 'kvm' group or fix permissions)",
        )
    return True, "present and accessible"


def _probe_guest_waypipe(active: SSHControlTransport, *, mode: str) -> tuple[bool, str]:
    result = active._run_ssh(
        "command -v waypipe && waypipe --version",
        check=False,
        use_control_master=True,
    )
    if result.returncode != 0:
        return False, "missing inside guest (install waypipe in the VM)"
    text = result.stdout.decode("utf-8", errors="replace")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    waypipe_path = lines[0] if lines else "waypipe"
    version_line = next((line for line in lines if parse_waypipe_version(line) is not None), "")
    parsed = parse_waypipe_version(text)
    detail = version_line or waypipe_path
    if mode != "hybrid":
        return True, f"{detail} ({waypipe_path})" if version_line else detail
    help_result = active._run_ssh(
        "waypipe --help 2>&1 || true",
        check=False,
        use_control_master=True,
    )
    help_text = help_result.stdout.decode("utf-8", errors="replace")
    supports_vsock = (parsed is not None and parsed >= LEGACY_WAYPIPE_VERSION) or (
        "--vsock" in help_text
    )
    if supports_vsock:
        return True, f"{detail} (supports --vsock)"
    return (
        False,
        f"{detail}: legacy guest waypipe lacks --vsock "
        "(upgrade guest waypipe to >= 0.10 for hybrid mode)",
    )


def run_doctor(
    cfg: RuntimeConfig,
    *,
    transport: TransportBackend | None = None,
    out: TextIO | None = None,
) -> int:
    """Runs host and optional guest diagnostics for the selected transport mode."""
    stream = out if out is not None else sys.stdout
    ok_all = True

    def report(label: str, ok: bool, detail: str, *, optional: bool = False) -> None:
        nonlocal ok_all
        tag = "OK" if ok else ("WARN" if optional else "FAIL")
        print(f"[{tag:<4}] {label:<28} {detail}", file=stream)
        if not ok and not optional:
            ok_all = False

    print(
        f"wayport {__version__} (build {get_build_id()}) doctor "
        f"(mode={cfg.mode}, compression={cfg.compression}, no_gpu={cfg.no_gpu})",
        file=stream,
    )
    print(SEPARATOR, file=stream)

    if is_compiled_binary():
        compiled_path = resolve_compiled_binary_path()
        runtime_detail = (
            f"compiled ELF binary: {compiled_path}"
            if compiled_path is not None
            else "compiled ELF binary (path unavailable)"
        )
    else:
        package_dir = Path(__file__).resolve().parent.parent
        runtime_detail = (
            f"Python {sys.version.split()[0]} ({sys.executable}), package: {package_dir}"
        )
    report("Runtime", True, runtime_detail)

    explicit_cfg = Path(cfg.explicit_config_path) if cfg.explicit_config_path else None
    cfg_path = resolve_config_path(explicit_cfg)
    cfg_note = "present" if cfg_path.is_file() else "not created yet (using defaults)"
    report("Config file", True, f"{cfg_path} ({cfg_note})")

    waypipe_bin, waypipe_detail, waypipe_version = _probe_host_waypipe()
    report("Host waypipe", waypipe_bin is not None, waypipe_detail)
    if waypipe_version is not None and waypipe_version < LEGACY_WAYPIPE_VERSION:
        if cfg.effective_mask_legacy_protocols:
            compat_note = (
                "legacy C waypipe (<0.10): incompatible 0.10+ protocols "
                "auto-masked when compression=none"
            )
        else:
            compat_note = (
                "legacy C waypipe (<0.10): consider compression=none or "
                "upgrading host waypipe to 0.11+"
            )
        report("Waypipe protocol compat", True, compat_note, optional=True)

    wayland_ok, wayland_detail = _wayland_session_status()
    report("Wayland session", wayland_ok, wayland_detail, optional=True)

    for label, lib_ok, lib_detail in _probe_python_libraries():
        report(label, lib_ok, lib_detail)

    bus_ok, bus_detail = _session_dbus_status()
    report("Session D-Bus", bus_ok, bus_detail, optional=True)
    systemctl_bin = shutil.which("systemctl")
    report(
        "systemctl --user",
        bool(systemctl_bin),
        systemctl_bin or "missing (systemd user units unavailable)",
        optional=True,
    )

    if cfg.mode in ("hybrid", "vsock"):
        has_af_vsock = hasattr(socket, "AF_VSOCK")
        report(
            "Python socket.AF_VSOCK",
            has_af_vsock,
            "supported" if has_af_vsock else "not supported by Python build",
        )
        vhost_ok, vhost_detail = _vhost_vsock_status()
        report("Host /dev/vhost-vsock", vhost_ok, vhost_detail)

    if cfg.mode in ("hybrid", "ssh"):
        ssh_bin = shutil.which("ssh")
        report(
            "OpenSSH client (ssh)",
            bool(ssh_bin),
            ssh_bin or "missing (install openssh-client)",
        )

    has_target = (cfg.mode == "vsock" and cfg.vsock_cid is not None) or (
        cfg.mode != "vsock" and bool(cfg.vm_target)
    )
    if not has_target:
        report(
            "Target connectivity",
            False,
            "skipped (pass --target or --cid, or set default_target in config.toml)",
            optional=True,
        )
    else:
        active = transport if transport is not None else create_control_transport(cfg)
        ping: PingResponse | None = None
        try:
            health_ok, health_detail = active.check_health()
        except (TransportError, ConfigError, OSError) as exc:
            report(f"Guest health ({cfg.vm_label})", False, str(exc))
        else:
            report(f"Guest health ({cfg.vm_label})", health_ok, health_detail)
        try:
            ping = active.ensure_guest_ready()
        except (TransportError, ConfigError, OSError) as exc:
            report(f"Guest control plane ({cfg.vm_label})", False, str(exc))
        else:
            host_build = get_build_id()
            build_matches = ping.build_id == host_build
            detail = (
                f"version={ping.version or 'unknown'}, "
                f"build_id={ping.build_id or 'unknown'} "
                f"({'matches host' if build_matches else 'mismatch'}), "
                f"arch={ping.arch or 'unknown'}, uid={ping.uid}, "
                f"runtime_dir={ping.runtime_dir or 'unknown'}"
            )
            report(f"Guest control plane ({cfg.vm_label})", True, detail)
            if not build_matches:
                report(
                    "Guest build_id",
                    False,
                    f"guest={ping.build_id or 'unknown'} host={host_build} "
                    "(re-run `wayport install-guest`)",
                    optional=True,
                )

        if ping is not None and cfg.mode in ("hybrid", "vsock"):
            if ping.vsock_cid is not None and ping.vsock_cid >= 3:
                report("Guest VSOCK CID", True, f"{ping.vsock_cid} (guest /dev/vsock)")
            elif cfg.mode == "hybrid":
                if ping.vsock_cid is None:
                    report(
                        "Guest VSOCK CID",
                        False,
                        "/dev/vsock missing inside guest VM "
                        "(Virtio VSOCK device not attached)",
                    )
                else:
                    report(
                        "Guest VSOCK CID",
                        False,
                        f"invalid guest CID {ping.vsock_cid} (expected >= 3)",
                    )
            else:
                try:
                    expected_cid = active.resolve_expected_vsock_cid()
                except (TransportError, ConfigError, OSError) as exc:
                    report("Guest VSOCK CID", False, str(exc))
                else:
                    if expected_cid >= 3:
                        report("Guest VSOCK CID", True, f"{expected_cid} (configured CID)")
                    else:
                        report(
                            "Guest VSOCK CID",
                            False,
                            f"invalid CID {expected_cid} (expected >= 3)",
                        )

        if cfg.mode in ("hybrid", "ssh") and isinstance(active, SSHControlTransport):
            try:
                guest_wp_ok, guest_wp_detail = _probe_guest_waypipe(active, mode=cfg.mode)
            except (TransportError, ConfigError, OSError) as exc:
                report("Guest waypipe", False, str(exc))
            else:
                report("Guest waypipe", guest_wp_ok, guest_wp_detail)

    print(SEPARATOR, file=stream)
    print(f"Result: {'READY' if ok_all else 'ISSUES DETECTED'}", file=stream)
    return 0 if ok_all else 1
