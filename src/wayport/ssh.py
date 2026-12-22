# SPDX-License-Identifier: GPL-3.0-or-later
"""Managed OpenSSH ControlMaster helpers, remote path quoting, and guest bundle builders."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import os
import shlex
import subprocess
import tarfile
from pathlib import Path

from wayport.config import HostPaths, RuntimeConfig, resolve_host_paths
from wayport.constants import (
    GUEST_BIN_DIR,
    SSH_SERVER_ALIVE_COUNT_MAX,
    SSH_SERVER_ALIVE_INTERVAL,
)

MAX_UNIX_SOCKET_PATH_BYTES: int = 95


def control_master_socket_path(cfg: RuntimeConfig, paths: HostPaths) -> Path | None:
    """Returns a short deterministic ControlMaster socket path, or None when unavailable."""
    digest = hashlib.sha256(cfg.target_id.encode("utf-8")).hexdigest()[:12]
    cm_dir = paths.runtime_dir / "wayport"
    try:
        cm_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(cm_dir, 0o700)
    except OSError:
        return None
    sock_path = cm_dir / f"cm-{digest}.sock"
    if len(str(sock_path).encode("utf-8")) > MAX_UNIX_SOCKET_PATH_BYTES:
        return None
    return sock_path


def build_ssh_base_cmd(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
    use_control_master: bool = True,
) -> list[str]:
    """Builds the base OpenSSH invocation (options + destination target)."""
    cmd: list[str] = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={cfg.ssh_connect_timeout}",
        "-o",
        f"ServerAliveInterval={SSH_SERVER_ALIVE_INTERVAL}",
        "-o",
        f"ServerAliveCountMax={SSH_SERVER_ALIVE_COUNT_MAX}",
    ]
    if use_control_master:
        resolved_paths = paths if paths is not None else resolve_host_paths()
        sock_path = control_master_socket_path(cfg, resolved_paths)
        if sock_path is not None:
            cmd.extend([
                "-o",
                "ControlMaster=auto",
                "-o",
                "ControlPersist=60",
                "-o",
                f"ControlPath={sock_path}",
            ])
    else:
        cmd.extend(["-o", "ControlMaster=no", "-o", "ControlPath=none"])
    for opt in cfg.ssh_extra_options:
        cmd.extend(["-o", opt])
    cmd.append(cfg.vm_target)
    return cmd


def close_control_master(cfg: RuntimeConfig, *, paths: HostPaths | None = None) -> None:
    """Best-effort `ssh -O exit` shutdown of the managed ControlMaster for `cfg`."""
    if not cfg.vm_target:
        return
    resolved_paths = paths if paths is not None else resolve_host_paths()
    sock_path = control_master_socket_path(cfg, resolved_paths)
    if sock_path is None:
        return
    cmd = [
        "ssh",
        "-O",
        "exit",
        "-o",
        f"ControlPath={sock_path}",
        "-o",
        "BatchMode=yes",
        cfg.vm_target,
    ]
    with contextlib.suppress(OSError, ValueError):
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def remote_guest_dir_expr(guest_bin_dir: str) -> str:
    """Returns a shell word for the guest bin directory, expanding leading `~/` via `$HOME`."""
    raw = (guest_bin_dir or "").strip()
    if not raw or raw == ".":
        return "."
    if raw == "~":
        return '"$HOME"'
    if raw.startswith("~/"):
        rest = raw[2:].strip("/")
        if not rest:
            return '"$HOME"'
        return f'"$HOME"/{shlex.quote(rest)}'
    cleaned = raw.rstrip("/") or "/"
    return shlex.quote(cleaned)


def quote_remote_guest_path(guest_bin_dir: str, filename: str) -> str:
    """Shell-quotes `<guest_bin_dir>/<filename>`, expanding leading `~/` via `"$HOME"/`."""
    raw = (guest_bin_dir or "").strip()
    if not raw or raw == ".":
        return shlex.quote(filename)
    if raw == "~":
        return f'"$HOME"/{shlex.quote(filename)}'
    if raw.startswith("~/"):
        rest = raw[2:].strip("/")
        rel = f"{rest}/{filename}" if rest else filename
        return f'"$HOME"/{shlex.quote(rel)}'
    cleaned = raw.rstrip("/") or "/"
    full = f"/{filename}" if cleaned == "/" else f"{cleaned}/{filename}"
    return shlex.quote(full)


def _escape_double_quoted(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("`", "\\`")
    )


def render_guest_wayport_wrapper(guest_bin_dir: str = GUEST_BIN_DIR) -> str:
    """Renders the guest `wayport` sh wrapper that runs the synced source bundle."""
    raw = (guest_bin_dir or "").strip() or "~/.local/bin"
    if raw == "~":
        src_path = "$HOME/.wayport-src"
    elif raw.startswith("~/"):
        rest = raw[2:].strip("/")
        src_path = (
            f"$HOME/{_escape_double_quoted(rest)}/.wayport-src"
            if rest
            else "$HOME/.wayport-src"
        )
    else:
        cleaned = raw.rstrip("/") or "/"
        src_path = f"{_escape_double_quoted(cleaned)}/.wayport-src"
    return (
        "#!/usr/bin/env sh\n"
        f'PYTHONPATH="{src_path}${{PYTHONPATH:+:$PYTHONPATH}}" '
        'exec "${WAYPORT_GUEST_PYTHON:-python3}" -m wayport "$@"\n'
    )


def build_source_bundle() -> bytes:
    """Builds a deterministic in-memory `tar.gz` containing `wayport/**/*.py`."""
    import wayport as wayport_pkg

    package_root = Path(wayport_pkg.__file__).resolve().parent
    sources = sorted(
        package_root.rglob("*.py"),
        key=lambda p: p.relative_to(package_root).as_posix(),
    )
    buffer = io.BytesIO()
    with (
        gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tf,
    ):
        for src in sources:
            rel_path = src.relative_to(package_root).as_posix()
            data = src.read_bytes()
            info = tarfile.TarInfo(name=f"wayport/{rel_path}")
            info.size = len(data)
            info.mtime = 0
            info.mode = 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            tf.addfile(info, io.BytesIO(data))
    return buffer.getvalue()
