# SPDX-License-Identifier: GPL-3.0-or-later
"""Host application listing, batch export, exact removal, and guest component install."""

from __future__ import annotations

import base64
import contextlib
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TextIO

from wayport import resolve_compiled_binary_path
from wayport.config import HostPaths, RuntimeConfig, resolve_host_paths
from wayport.constants import (
    GUEST_SYSTEMD_UNIT_NAME,
    ConfigError,
    ProtocolError,
    TransportError,
)
from wayport.desktop import (
    canonicalize_app_id,
    exported_desktop_filename,
    extract_icon_name,
    parse_desktop_metadata,
    save_guest_icon,
    transform_desktop_file,
)
from wayport.host.systemd import (
    disable_and_remove_tray_service,
    enable_tray_service,
    render_guest_daemon_service_unit,
    resolve_host_wayport_cmd,
)
from wayport.protocol import ExportedAppItem, ExportedIconData
from wayport.ssh import render_guest_wayport_wrapper
from wayport.transport.base import (
    TransportBackend,
    create_control_transport,
)


def _refresh_host_desktop_cache(apps_dir: Path) -> None:
    if shutil.which("update-desktop-database"):
        with contextlib.suppress(OSError):
            subprocess.run(
                ["update-desktop-database", str(apps_dir)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
    if shutil.which("kbuildsycoca6"):
        with contextlib.suppress(OSError):
            subprocess.run(
                ["kbuildsycoca6"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )


def list_guest_applications(
    cfg: RuntimeConfig,
    *,
    transport: TransportBackend | None = None,
    out: TextIO | None = None,
) -> int:
    """Prints guest applications as an aligned table and returns 0."""
    active = transport if transport is not None else create_control_transport(cfg)
    stream = out if out is not None else sys.stdout
    apps = active.list_apps()
    print(f"{'APP ID':<45} | {'APPLICATION NAME'}", file=stream)
    print("-" * 80, file=stream)
    for app in apps:
        print(f"{app.id:<45} | {app.name}", file=stream)
    return 0


def _build_fallback_bundle(
    transport: TransportBackend,
    req_ids: Sequence[str],
) -> tuple[list[ExportedAppItem], list[str]]:
    items: list[ExportedAppItem] = []
    missing: list[str] = []
    for raw_app_id in req_ids:
        try:
            content = transport.get_desktop(raw_app_id)
        except TransportError:
            missing.append(raw_app_id)
            continue
        icon_name = extract_icon_name(content)
        icon_data: ExportedIconData | None = None
        if icon_name:
            found = transport.get_icon(icon_name)
            if found is not None:
                ext, raw_bytes = found
                icon_data = ExportedIconData(
                    ext=ext,
                    b64=base64.b64encode(raw_bytes).decode("ascii"),
                )
        items.append(
            ExportedAppItem(
                app_id=raw_app_id,
                desktop_content=content,
                icon_name=icon_name,
                icon=icon_data,
            )
        )
    return items, missing


def export_applications(
    cfg: RuntimeConfig,
    app_ids: Sequence[str],
    *,
    transport: TransportBackend | None = None,
    paths: HostPaths | None = None,
    wayport_cmd: Sequence[str] | None = None,
) -> int:
    """Exports guest `.desktop` launchers and icons using one batch RPC (PERF-5)."""
    resolved = paths if paths is not None else resolve_host_paths()
    active = transport if transport is not None else create_control_transport(cfg, paths=resolved)
    ping = active.ensure_guest_ready()
    cmd = list(wayport_cmd) if wayport_cmd is not None else resolve_host_wayport_cmd()
    req_ids = list(app_ids)

    items: list[ExportedAppItem] = []
    missing: list[str] = []
    if "export_bundle" in ping.capabilities:
        bundle = active.export_bundle(req_ids)
        items = list(bundle.items)
        missing = list(bundle.missing)
    else:
        items, missing = _build_fallback_bundle(active, req_ids)

    resolved.apps_dir.mkdir(parents=True, exist_ok=True)
    exported_count = 0
    for item in items:
        try:
            canonical_id = canonicalize_app_id(item.app_id)
        except (ValueError, ConfigError) as exc:
            print(f"[WARN] Invalid application id {item.app_id!r}: {exc}", file=sys.stderr)
            continue
        host_icon_path: str | None = None
        if item.icon is not None and item.icon.b64:
            try:
                raw_icon = base64.b64decode(item.icon.b64, validate=True)
                icon_path = save_guest_icon(
                    raw_icon,
                    item.icon.ext,
                    cfg=cfg,
                    app_id=canonical_id,
                    paths=resolved,
                )
                host_icon_path = str(icon_path)
            except (ValueError, ProtocolError, ConfigError) as exc:
                print(
                    f"[WARN] Skipping unsafe or invalid icon for '{canonical_id}': {exc}",
                    file=sys.stderr,
                )
        try:
            transformed = transform_desktop_file(
                item.desktop_content,
                app_id=canonical_id,
                cfg=cfg,
                wayport_cmd=cmd,
                host_icon_path=host_icon_path,
            )
        except ConfigError as exc:
            print(f"[WARN] Skipping '{canonical_id}': {exc}", file=sys.stderr)
            continue
        target_file = resolved.apps_dir / exported_desktop_filename(cfg, canonical_id)
        tmp_file = target_file.with_name(f".{target_file.name}.tmp.{os.getpid()}")
        tmp_file.write_text(transformed, encoding="utf-8")
        tmp_file.chmod(0o644)
        os.replace(tmp_file, target_file)
        print(f"[OK] Exported '{canonical_id}' -> {target_file}")
        exported_count += 1

    for missing_id in missing:
        print(
            f"[WARN] Application '{missing_id}' not found on '{cfg.vm_label}'. Skipping.",
            file=sys.stderr,
        )

    if exported_count > 0:
        try:
            enabled = enable_tray_service(cfg, paths=resolved)
            if enabled:
                print(f"[OK] Enabled & restarted host tray service: {cfg.systemd_service_name}")
            elif shutil.which("systemctl") is None:
                print(
                    f"[WARN] systemctl --user is unavailable; wrote tray unit without enabling: "
                    f"{cfg.systemd_service_name}",
                    file=sys.stderr,
                )
        except OSError as exc:
            print(f"[WARN] Could not enable host tray service: {exc}", file=sys.stderr)
        _refresh_host_desktop_cache(resolved.apps_dir)
        print("[DONE] Desktop launcher cache updated.")

    return 0 if exported_count > 0 and not missing else 1


def _canonical_or_none(value: str) -> str | None:
    try:
        return canonicalize_app_id(value)
    except (ValueError, ConfigError):
        return None


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.resolve()
    except OSError:
        return None


def _iter_desktop_files(apps_dir: Path) -> list[Path]:
    if not apps_dir.is_dir():
        return []
    try:
        return sorted(apps_dir.glob("*.desktop"))
    except OSError:
        return []


def _legacy_exec_matches_cfg(cfg: RuntimeConfig, exec_value: str) -> bool:
    if not exec_value:
        return False
    try:
        tokens = shlex.split(exec_value)
    except ValueError:
        return False
    for i, tok in enumerate(tokens):
        if tok == "--target" and i + 1 < len(tokens) and tokens[i + 1] == cfg.vm_target:
            return True
        if tok == "--cid" and i + 1 < len(tokens) and cfg.vsock_cid is not None:
            try:
                if int(tokens[i + 1]) == cfg.vsock_cid:
                    return True
            except ValueError:
                continue
    return False


def _desktop_belongs_to_cfg(
    cfg: RuntimeConfig,
    path: Path,
    meta: Mapping[str, str],
    requested: set[str],
    *,
    remove_all: bool,
) -> bool:
    target_meta = meta.get("X-Wayport-Target")
    if target_meta is not None:
        return target_meta == cfg.target_id
    if meta.get("X-Wayport-Managed") == "true":
        return meta.get("X-Wayport-VM") == cfg.vm_slug
    if "X-Wayport-Managed" in meta or "X-Wayport-VM" in meta:
        return False
    # Legacy v0.2.x exports carry no X-Wayport-* metadata.
    if not remove_all:
        prefix = f"wayport-{cfg.vm_slug}-"
        if path.name.startswith(prefix):
            stem = path.name[: -len(".desktop")] if path.name.endswith(".desktop") else path.name
            legacy_id = stem[len(prefix):]
            canonical_legacy = _canonical_or_none(legacy_id)
            if canonical_legacy is not None and canonical_legacy in requested:
                return True
        return False
    return _legacy_exec_matches_cfg(cfg, meta.get("Exec", ""))


def _desktop_app_id_matches(
    cfg: RuntimeConfig,
    path: Path,
    meta: Mapping[str, str],
    requested: set[str],
) -> bool:
    app_meta = meta.get("X-Wayport-App-Id")
    if app_meta is not None:
        canonical_meta = _canonical_or_none(app_meta)
        return canonical_meta is not None and canonical_meta in requested
    stem = path.name[: -len(".desktop")] if path.name.endswith(".desktop") else path.name
    prefix = f"wayport-{cfg.vm_slug}-"
    legacy_id = stem[len(prefix):] if stem.startswith(prefix) else stem
    canonical_legacy = _canonical_or_none(legacy_id)
    return canonical_legacy is not None and canonical_legacy in requested


def remove_applications(
    cfg: RuntimeConfig,
    app_ids: Sequence[str],
    *,
    remove_all: bool = False,
    paths: HostPaths | None = None,
) -> int:
    """Removes exported launchers, orphan icons, and (when appropriate) the tray service."""
    resolved = paths if paths is not None else resolve_host_paths()
    apps_dir = resolved.apps_dir
    icons_dir = resolved.icons_dir

    requested: set[str] = set()
    for raw in app_ids:
        canonical = _canonical_or_none(raw)
        if canonical is not None:
            requested.add(canonical)

    to_remove: list[tuple[Path, dict[str, str]]] = []
    for path in _iter_desktop_files(apps_dir):
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        meta = parse_desktop_metadata(content)
        if not _desktop_belongs_to_cfg(cfg, path, meta, requested, remove_all=remove_all):
            continue
        if not remove_all and not _desktop_app_id_matches(cfg, path, meta, requested):
            continue
        to_remove.append((path, meta))

    icons_root_resolved = _safe_resolve(icons_dir)
    removed_icons: set[Path] = set()
    for path, meta in to_remove:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[WARN] Failed to remove {path}: {exc}", file=sys.stderr)
            continue
        print(f"[REMOVED] {path}")
        icon_value = meta.get("Icon", "").strip()
        if icon_value and icons_root_resolved is not None:
            resolved_icon = _safe_resolve(Path(icon_value))
            if resolved_icon is not None and resolved_icon.is_relative_to(icons_root_resolved):
                removed_icons.add(resolved_icon)

    if removed_icons:
        still_referenced: set[Path] = set()
        for path in _iter_desktop_files(apps_dir):
            try:
                content = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            meta = parse_desktop_metadata(content)
            icon_value = meta.get("Icon", "").strip()
            if icon_value:
                resolved_icon = _safe_resolve(Path(icon_value))
                if resolved_icon is not None:
                    still_referenced.add(resolved_icon)
        for icon_path in sorted(removed_icons):
            if icon_path in still_referenced:
                continue
            try:
                if icon_path.is_file():
                    icon_path.unlink()
                    print(f"[REMOVED] {icon_path}")
            except OSError as exc:
                print(f"[WARN] Failed to remove icon {icon_path}: {exc}", file=sys.stderr)

    remaining_for_cfg = False
    for path in _iter_desktop_files(apps_dir):
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        meta = parse_desktop_metadata(content)
        if _desktop_belongs_to_cfg(cfg, path, meta, requested, remove_all=True):
            remaining_for_cfg = True
            break

    if remove_all or not remaining_for_cfg:
        disable_and_remove_tray_service(cfg, paths=resolved)

    _refresh_host_desktop_cache(apps_dir)
    print("[DONE] Desktop launcher cache updated.")
    return 0


def install_local_guest_components(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
) -> None:
    """Installs the guest `wayport` entry and `wayport-guest.service` locally."""
    resolved = paths if paths is not None else resolve_host_paths()
    bin_dir = Path(cfg.guest_bin_dir).expanduser()
    bin_dir.mkdir(parents=True, exist_ok=True)
    final_bin = bin_dir / "wayport"

    if (compiled_bin := resolve_compiled_binary_path()) is not None:
        try:
            same_file = compiled_bin == final_bin.resolve()
        except OSError:
            same_file = False
        if not same_file:
            try:
                payload = compiled_bin.read_bytes()
            except OSError as exc:
                raise TransportError(f"Cannot read compiled wayport binary: {exc}") from exc
            tmp_bin = bin_dir / f".wayport.tmp.{os.getpid()}"
            tmp_bin.write_bytes(payload)
            tmp_bin.chmod(0o755)
            os.replace(tmp_bin, final_bin)
    else:
        import wayport as wayport_pkg

        package_root = Path(wayport_pkg.__file__).resolve().parent
        src_root = bin_dir / ".wayport-src"
        tmp_src = bin_dir / f".wayport-src.tmp.{os.getpid()}"
        if tmp_src.exists():
            shutil.rmtree(tmp_src, ignore_errors=True)
        shutil.copytree(
            package_root,
            tmp_src / "wayport",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        backup = bin_dir / f".wayport-src.old.{os.getpid()}"
        if src_root.exists():
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            os.replace(src_root, backup)
        os.replace(tmp_src, src_root)
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        wrapper = render_guest_wayport_wrapper(cfg.guest_bin_dir)
        tmp_bin = bin_dir / f".wayport.tmp.{os.getpid()}"
        tmp_bin.write_text(wrapper, encoding="utf-8")
        tmp_bin.chmod(0o755)
        os.replace(tmp_bin, final_bin)
    print(f"[OK] Installed {final_bin}")

    resolved.systemd_user_dir.mkdir(parents=True, exist_ok=True)
    unit_path = resolved.systemd_user_dir / GUEST_SYSTEMD_UNIT_NAME
    unit_path.write_text(render_guest_daemon_service_unit(cfg), encoding="utf-8")
    print(f"[OK] Wrote {unit_path}")

    if shutil.which("systemctl"):
        for args in (
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", GUEST_SYSTEMD_UNIT_NAME],
            ["systemctl", "--user", "restart", GUEST_SYSTEMD_UNIT_NAME],
        ):
            try:
                subprocess.run(args, check=False)
            except OSError:
                break
        print(
            f"[OK] Enabled & started {GUEST_SYSTEMD_UNIT_NAME} "
            f"(AF_VSOCK port {cfg.vsock_control_port})"
        )
    else:
        print(
            f"[WARN] systemctl not found; start {final_bin} guest daemon "
            f"--control-port {cfg.vsock_control_port} manually."
        )

    if shutil.which("loginctl"):
        user_name = os.environ.get("USER") or Path.home().name
        try:
            subprocess.run(
                ["loginctl", "enable-linger", user_name],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            chk = subprocess.run(
                ["loginctl", "show-user", user_name, "-p", "Linger"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                check=False,
            )
            if "Linger=yes" in chk.stdout:
                print(
                    f"[OK] Enabled systemd linger for '{user_name}' "
                    "(starts at boot without login)"
                )
            else:
                print(
                    f"[WARN] Could not enable systemd linger automatically for '{user_name}'. "
                    f"Run `sudo loginctl enable-linger {user_name}` so "
                    f"{GUEST_SYSTEMD_UNIT_NAME} starts on VM boot without login.",
                    file=sys.stderr,
                )
        except OSError:
            pass


def install_guest_components(
    cfg: RuntimeConfig,
    *,
    local: bool = False,
    transport: TransportBackend | None = None,
    paths: HostPaths | None = None,
) -> int:
    """Installs the guest `wayport` binary/wrapper and `wayport-guest.service`."""
    resolved = paths if paths is not None else resolve_host_paths()
    if local:
        install_local_guest_components(cfg, paths=resolved)
        return 0
    active = transport if transport is not None else create_control_transport(cfg, paths=resolved)
    active.install_guest_service(local=False)
    print(
        f"[OK] Installed guest wayport & enabled {GUEST_SYSTEMD_UNIT_NAME} on "
        f"'{cfg.vm_target}' (AF_VSOCK control port {cfg.vsock_control_port})."
    )
    print("     You can now use pure socket mode without SSH: `wayport --mode vsock --cid <CID> list`")
    return 0
