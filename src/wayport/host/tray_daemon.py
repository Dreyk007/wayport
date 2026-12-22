# SPDX-License-Identifier: GPL-3.0-or-later
"""Async dbus-fast + Pillow host System Tray & Notification bridge daemon."""

import asyncio
import base64
import binascii
import contextlib
import hashlib
import importlib
import inspect
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, cast

from dbus_fast import (
    BusType,
    Message,
    MessageType,
    PropertyAccess,
    Variant,
)
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import (
    DBusBool,
    DBusInt32,
    DBusObjectPath,
    DBusSignature,
    DBusStr,
    DBusUInt32,
    DBusVariant,
)
from dbus_fast.service import ServiceInterface, dbus_property, method
from dbus_fast.service import signal as dbus_signal
from PIL import Image, UnidentifiedImageError

from wayport import protocol
from wayport.config import HostPaths, RuntimeConfig, resolve_host_paths
from wayport.constants import (
    TRAY_ACCEPT_TIMEOUT_SEC,
    TRAY_ICON_SIZE,
    TRAY_MAX_ICON_BYTES,
    TRAY_MAX_PIXMAP_BYTES,
    TRAY_MAX_PIXMAP_DIMENSION,
    TRAY_RECONNECT_DELAY_SEC,
    VMADDR_CID_ANY,
    ProtocolError,
)

# ------------------------------------------------------------------------------
# Constants and D-Bus identifiers
# ------------------------------------------------------------------------------

DBUS_CALL_TIMEOUT_SEC: float = 1.5
NOTIF_MAP_MAX_ENTRIES: int = 256
MAX_WIRE_LINE_BYTES: int = 64 * 1024 * 1024
ALLOWED_THEME_EXTENSIONS: frozenset[str] = frozenset({".png", ".svg", ".xpm", ".theme"})
RASTERIZABLE_ICON_EXTENSIONS: tuple[str, ...] = (".png", ".xpm")

SNI_IFACE = "org.kde.StatusNotifierItem"
SNW_IFACE = "org.kde.StatusNotifierWatcher"
SNW_BUS_NAME = "org.kde.StatusNotifierWatcher"
SNW_BUS_NAME_FDO = "org.freedesktop.StatusNotifierWatcher"
SNW_OBJ_PATH = "/StatusNotifierWatcher"
DBUSMENU_IFACE = "com.canonical.dbusmenu"
NOTIF_BUS_NAME = "org.freedesktop.Notifications"
NOTIF_OBJ_PATH = "/org/freedesktop/Notifications"
NOTIF_IFACE = "org.freedesktop.Notifications"
SNI_OBJ_PATH = "/StatusNotifierItem"
MENU_OBJ_PATH = "/MenuBar"

MenuEventId = Literal["clicked", "opened", "closed", "hovered"]
MENU_EVENT_IDS: frozenset[str] = frozenset({"clicked", "opened", "closed", "hovered"})
STATUS_ICON_SUFFIX_RE = re.compile(r"_status_icon_\d+$")

DBusStrList = Annotated[list[str], DBusSignature("as")]
DBusInt32List = Annotated[list[int], DBusSignature("ai")]
DBusPixmapList = Annotated[list[tuple[int, int, bytes]], DBusSignature("a(iiay)")]
DBusToolTip = Annotated[
    tuple[str, list[tuple[int, int, bytes]], str, str],
    DBusSignature("(sa(iiay)ss)"),
]
DBusMenuNodeTuple = tuple[int, dict[str, Variant], list[Variant]]
DBusMenuLayout = Annotated[tuple[int, DBusMenuNodeTuple], DBusSignature("u(ia{sv}av)")]
DBusGroupProperties = Annotated[
    list[tuple[int, dict[str, Variant]]],
    DBusSignature("a(ia{sv})"),
]
DBusEventGroupInput = Annotated[
    list[tuple[int, str, Variant, int]],
    DBusSignature("a(isvu)"),
]
DBusLayoutUpdated = Annotated[tuple[int, int], DBusSignature("ui")]
DBusAboutToShowGroupOutput = Annotated[
    tuple[list[int], list[int]],
    DBusSignature("aiai"),
]
DBusItemsPropertiesUpdated = Annotated[
    tuple[list[tuple[int, dict[str, Variant]]], list[tuple[int, list[str]]]],
    DBusSignature("a(ia{sv})a(ias)"),
]


def _log_warn(message: str) -> None:
    try:
        sys.stderr.write(f"[TRAY-WARN] {message}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def _log_info(message: str) -> None:
    try:
        sys.stderr.write(f"[TRAY] {message}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _format_remote_ssh_command(
    remote_cmd: Sequence[str],
    args: Sequence[str],
) -> str:
    """Formats a remote wayport command and its arguments as one shell-quoted string."""
    words: list[str] = []
    for token in remote_cmd:
        text = str(token)
        if text.startswith('"$HOME"') or (
            len(text) >= 2 and text[0] == "'" and text[-1] == "'"
        ):
            words.append(text)
        else:
            words.append(shlex.quote(text))
    for arg in args:
        words.append(shlex.quote(str(arg)))
    return " ".join(words)


# ------------------------------------------------------------------------------
# DbusVariantWire -> dbus-fast Variant reconstruction
# ------------------------------------------------------------------------------


def wire_variant_to_dbus(wire: protocol.DbusVariantWire) -> Variant:
    """Reconstructs a dbus-fast Variant from a full-width DbusVariantWire."""
    tag = wire.t
    value = wire.v
    if tag == "b":
        return Variant("b", bool(value))
    if tag == "i":
        return Variant("i", int(value))
    if tag == "u":
        return Variant("u", int(value) & 0xFFFFFFFF)
    if tag == "x":
        return Variant("x", int(value))
    if tag == "t":
        return Variant("t", int(value) & 0xFFFFFFFFFFFFFFFF)
    if tag == "d":
        return Variant("d", float(value))
    if tag == "s":
        return Variant("s", str(value))
    if tag == "ay":
        try:
            raw = base64.b64decode(str(value))
        except (binascii.Error, ValueError):
            raw = b""
        return Variant("ay", raw)
    if tag == "aas":
        rows = [[str(cell) for cell in row] for row in (value or [])]
        return Variant("aas", rows)
    return Variant("s", str(value))


def pack_pixmap_frames(frames: Sequence[protocol.PixmapFrame]) -> list[tuple[int, int, bytes]]:
    packed: list[tuple[int, int, bytes]] = []
    for frame in frames:
        try:
            width = int(frame.w)
            height = int(frame.h)
            raw = base64.b64decode(frame.b64)
        except (binascii.Error, TypeError, ValueError):
            continue
        if width <= 0 or height <= 0 or not raw:
            continue
        if width > TRAY_MAX_PIXMAP_DIMENSION or height > TRAY_MAX_PIXMAP_DIMENSION:
            continue
        if len(raw) > TRAY_MAX_PIXMAP_BYTES or width * height * 4 > TRAY_MAX_PIXMAP_BYTES:
            continue
        packed.append((width, height, raw))
    return packed


def strip_status_icon_suffix(name: str) -> str:
    return STATUS_ICON_SUFFIX_RE.sub("", name)


def badge_title(title: str, vm_label: str) -> str:
    cleaned = title.strip()
    if not vm_label:
        return cleaned
    suffix = f"[{vm_label}]"
    if suffix.lower() in cleaned.lower():
        return cleaned
    return f"{cleaned} {suffix}"


# ------------------------------------------------------------------------------
# Host-side Pillow icon rasterization (PERF-4)
# ------------------------------------------------------------------------------


def rasterize_icon_to_argb32(
    icon_path: Path,
    size: int = TRAY_ICON_SIZE,
) -> tuple[int, int, bytes] | None:
    """Rasterizes an icon to network-byte-order ARGB32 (A, R, G, B) with Pillow."""
    try:
        if not icon_path.is_file():
            return None
        with Image.open(icon_path) as image:
            rgba = image.convert("RGBA")
            width, height = rgba.size
            if width <= 0 or height <= 0:
                return None
            if width > size or height > size:
                rgba.thumbnail((size, size), Image.Resampling.LANCZOS)
                width, height = rgba.size
            red, green, blue, alpha = rgba.split()
            argb = Image.merge("RGBA", (alpha, red, green, blue)).tobytes()
            if len(argb) != width * height * 4 or len(argb) > TRAY_MAX_ICON_BYTES:
                return None
            return (int(width), int(height), argb)
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


def find_rasterizable_icon(theme_dir: Path, icon_name: str) -> Path | None:
    if not icon_name or not theme_dir.is_dir():
        return None
    base = Path(icon_name).name
    if not base or base in (".", ".."):
        return None
    direct_candidates: list[Path] = []
    if Path(base).suffix.lower() in RASTERIZABLE_ICON_EXTENSIONS:
        direct_candidates.append(theme_dir / base)
    for extension in RASTERIZABLE_ICON_EXTENSIONS:
        direct_candidates.append(theme_dir / f"{base}{extension}")
    for candidate in direct_candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    try:
        entries = sorted(theme_dir.rglob("*"))
    except OSError:
        return None
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            if entry.name == base or (
                entry.stem == base and entry.suffix.lower() in RASTERIZABLE_ICON_EXTENSIONS
            ):
                return entry
        except OSError:
            continue
    return None


# ------------------------------------------------------------------------------
# Safe theme file sync + IconCacheManager (BUG-9 cache hygiene)
# ------------------------------------------------------------------------------


def sync_theme_files_safe(dest_dir: Path, theme_files: Mapping[str, str]) -> None:
    """Safely writes base64 theme files into dest_dir atomically with path validation."""
    if not theme_files:
        return
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_root = dest_dir.resolve()
    for rel_path, b64_data in theme_files.items():
        if not isinstance(rel_path, str) or not rel_path:
            continue
        if "\x00" in rel_path or "\\" in rel_path:
            continue
        rel = Path(rel_path)
        if rel.is_absolute() or not rel.parts or ".." in rel.parts:
            continue
        if rel.suffix.lower() not in ALLOWED_THEME_EXTENSIONS:
            continue
        if not isinstance(b64_data, str) or not b64_data:
            continue
        try:
            raw = base64.b64decode(b64_data, validate=True)
        except (binascii.Error, TypeError, ValueError):
            continue
        if len(raw) > TRAY_MAX_ICON_BYTES:
            continue
        cursor = resolved_root
        escaped = False
        for part in rel.parts:
            cursor = cursor / part
            try:
                if cursor.is_symlink():
                    target = cursor.resolve(strict=False)
                    if not target.is_relative_to(resolved_root):
                        escaped = True
                        break
            except OSError:
                escaped = True
                break
        if escaped:
            continue
        dest = resolved_root.joinpath(*rel.parts)
        try:
            resolved_dest = dest.resolve(strict=False)
        except OSError:
            continue
        if not resolved_dest.is_relative_to(resolved_root) or resolved_dest == resolved_root:
            continue
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".wp-", dir=str(dest.parent))
            try:
                with os.fdopen(tmp_fd, "wb") as handle:
                    handle.write(raw)
                os.replace(tmp_name, dest)
            except OSError:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)
        except OSError:
            continue


class IconCacheManager:
    """Manages per-instance tray icon cache directories and dead-PID pruning."""

    def __init__(self, cfg: RuntimeConfig, paths: HostPaths) -> None:
        self.cfg = cfg
        self.paths = paths
        self.base_dir = paths.tray_icons_dir
        self.instance_root = self.base_dir / f"{cfg.target_cache_key}-{os.getpid()}"

    def prune_stale_instances(self) -> None:
        if not self.base_dir.is_dir():
            return
        current_pid = os.getpid()
        try:
            entries = list(self.base_dir.iterdir())
        except OSError:
            return
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_dir():
                    continue
            except OSError:
                continue
            name = entry.name
            if "-" not in name:
                continue
            _, pid_part = name.rsplit("-", 1)
            if not pid_part.isdigit():
                continue
            try:
                pid = int(pid_part)
            except ValueError:
                continue
            if pid <= 0 or pid == current_pid:
                continue
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, OverflowError):
                shutil.rmtree(entry, ignore_errors=True)
            except (PermissionError, OSError):
                continue

    def ensure_instance_root(self) -> Path:
        self.instance_root.mkdir(parents=True, exist_ok=True)
        return self.instance_root

    def item_dir(self, item_key: str) -> Path:
        digest = hashlib.sha1(
            f"{self.cfg.vm_label}:{item_key}".encode()
        ).hexdigest()[:12]
        return self.instance_root / digest

    def cleanup(self) -> None:
        shutil.rmtree(self.instance_root, ignore_errors=True)


# ------------------------------------------------------------------------------
# Guest event line decoding (raw vsock JSONL + TRAY_JSON: stdio lines)
# ------------------------------------------------------------------------------


def decode_guest_event_line(line: bytes | str) -> protocol.TrayGuestEvent | None:
    if isinstance(line, bytes):
        stripped_bytes = line.strip()
        if not stripped_bytes:
            return None
        if stripped_bytes.startswith(protocol.TRAY_JSON_PREFIX_BYTES):
            try:
                return protocol.try_decode_tray_line(stripped_bytes)
            except ProtocolError as exc:
                _log_warn(f"Ignoring malformed TRAY_JSON event: {exc}")
                return None
        if not stripped_bytes.startswith(b"{"):
            return None
        try:
            return cast(
                protocol.TrayGuestEvent,
                protocol.decode_jsonl(stripped_bytes, protocol.TrayGuestEvent),
            )
        except ProtocolError as exc:
            _log_warn(f"Ignoring malformed tray event: {exc}")
            return None
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith(protocol.TRAY_JSON_PREFIX):
        try:
            return protocol.try_decode_tray_line(stripped)
        except ProtocolError as exc:
            _log_warn(f"Ignoring malformed TRAY_JSON event: {exc}")
            return None
    if not stripped.startswith("{"):
        return None
    try:
        return cast(
            protocol.TrayGuestEvent,
            protocol.decode_jsonl(stripped, protocol.TrayGuestEvent),
        )
    except ProtocolError as exc:
        _log_warn(f"Ignoring malformed tray event: {exc}")
        return None


def find_menu_node(
    node: protocol.MenuNodeWire | None,
    target_id: int,
) -> protocol.MenuNodeWire | None:
    if node is None:
        return None
    if int(node.id) == int(target_id):
        return node
    for child in node.children:
        found = find_menu_node(child, target_id)
        if found is not None:
            return found
    return None


# ------------------------------------------------------------------------------
# Host-exported StatusNotifierItem interface
# ------------------------------------------------------------------------------


class HostSNIInterface(ServiceInterface):
    """Host-side org.kde.StatusNotifierItem mirroring a guest tray item."""

    def __init__(
        self,
        item_key: str,
        state: protocol.TrayItemStateWire,
        *,
        send_command: Callable[[protocol.TrayHostCommand], None],
        icon_cache: IconCacheManager,
        vm_label: str,
    ) -> None:
        super().__init__(SNI_IFACE)
        self.item_key = item_key
        self.send_command = send_command
        self.icon_cache = icon_cache
        self.vm_label = vm_label
        self.host_theme_dir = ""
        self.state = state
        self._fallback_icon_pixmaps: list[tuple[int, int, bytes]] = []
        self._fallback_cache_key: tuple[str, str, int] | None = None
        self._id_suffix = hashlib.sha1(
            f"{vm_label}:{item_key}".encode()
        ).hexdigest()[:8]
        self.apply_state(state, emit_signals=False)

    def apply_state(
        self,
        new_state: protocol.TrayItemStateWire,
        emit_signals: bool = True,
    ) -> None:
        self.host_theme_dir = self._sync_theme_files(new_state)
        self.state = new_state
        self._refresh_fallback_pixmaps()
        if emit_signals:
            self.NewIcon()
            self.NewAttentionIcon()
            self.NewOverlayIcon()
            self.NewTitle()
            self.NewToolTip()
            self.NewStatus(str(new_state.Status or "Active"))

    def _sync_theme_files(self, state: protocol.TrayItemStateWire) -> str:
        if state.ThemeFiles is None:
            return self.host_theme_dir
        if not state.ThemeFiles:
            self._fallback_cache_key = None
            return ""
        dest_dir = self.icon_cache.item_dir(self.item_key)
        sync_theme_files_safe(dest_dir, state.ThemeFiles)
        return str(dest_dir.resolve())

    def _refresh_fallback_pixmaps(self) -> None:
        if self.state.IconPixmap:
            self._fallback_icon_pixmaps = []
            self._fallback_cache_key = None
            return
        icon_name = (self.state.IconName or "").strip()
        if not self.host_theme_dir or not icon_name:
            self._fallback_icon_pixmaps = []
            self._fallback_cache_key = None
            return
        icon_path = find_rasterizable_icon(Path(self.host_theme_dir), icon_name)
        if icon_path is None:
            self._fallback_icon_pixmaps = []
            self._fallback_cache_key = None
            return
        try:
            mtime_ns = int(icon_path.stat().st_mtime_ns)
        except OSError:
            mtime_ns = 0
        cache_key = (self.host_theme_dir, icon_name, mtime_ns)
        if cache_key == self._fallback_cache_key:
            return
        rasterized = rasterize_icon_to_argb32(icon_path, TRAY_ICON_SIZE)
        self._fallback_icon_pixmaps = [rasterized] if rasterized is not None else []
        self._fallback_cache_key = cache_key

    def _effective_icon_pixmaps(self) -> list[tuple[int, int, bytes]]:
        packed = pack_pixmap_frames(self.state.IconPixmap)
        if packed:
            return packed
        return list(self._fallback_icon_pixmaps)

    @dbus_property(access=PropertyAccess.READ)
    def Category(self) -> DBusStr:
        return self.state.Category or "ApplicationStatus"

    @dbus_property(access=PropertyAccess.READ)
    def Id(self) -> DBusStr:
        return f"vm_{self._id_suffix}_{self.state.Id or 'app'}"

    @dbus_property(access=PropertyAccess.READ)
    def Title(self) -> DBusStr:
        raw_name = self.state.Title or self.state.Id or "VM Application"
        return badge_title(strip_status_icon_suffix(raw_name), self.vm_label)

    @dbus_property(access=PropertyAccess.READ)
    def Status(self) -> DBusStr:
        return self.state.Status or "Active"

    @dbus_property(access=PropertyAccess.READ)
    def WindowId(self) -> DBusInt32:
        return int(self.state.WindowId or 0)

    @dbus_property(access=PropertyAccess.READ)
    def IconThemePath(self) -> DBusStr:
        return self.host_theme_dir

    @dbus_property(access=PropertyAccess.READ)
    def IconName(self) -> DBusStr:
        return self.state.IconName or ""

    @dbus_property(access=PropertyAccess.READ)
    def IconPixmap(self) -> DBusPixmapList:
        return self._effective_icon_pixmaps()

    @dbus_property(access=PropertyAccess.READ)
    def OverlayIconName(self) -> DBusStr:
        return self.state.OverlayIconName or ""

    @dbus_property(access=PropertyAccess.READ)
    def OverlayIconPixmap(self) -> DBusPixmapList:
        return pack_pixmap_frames(self.state.OverlayIconPixmap)

    @dbus_property(access=PropertyAccess.READ)
    def AttentionIconName(self) -> DBusStr:
        return self.state.AttentionIconName or ""

    @dbus_property(access=PropertyAccess.READ)
    def AttentionIconPixmap(self) -> DBusPixmapList:
        return pack_pixmap_frames(self.state.AttentionIconPixmap)

    @dbus_property(access=PropertyAccess.READ)
    def AttentionMovieName(self) -> DBusStr:
        return self.state.AttentionMovieName or ""

    @dbus_property(access=PropertyAccess.READ)
    def ToolTip(self) -> DBusToolTip:
        tooltip = self.state.ToolTip
        raw_title = tooltip.title or self.state.Title or self.state.Id or "VM Application"
        tooltip_title = badge_title(strip_status_icon_suffix(raw_title), self.vm_label)
        return (
            str(tooltip.icon_name or ""),
            pack_pixmap_frames(tooltip.pixmaps),
            tooltip_title,
            str(tooltip.desc or ""),
        )

    @dbus_property(access=PropertyAccess.READ)
    def ItemIsMenu(self) -> DBusBool:
        return bool(self.state.ItemIsMenu)

    @dbus_property(access=PropertyAccess.READ)
    def Menu(self) -> DBusObjectPath:
        return MENU_OBJ_PATH if self.state.MenuPath else "/NO_DBUSMENU"

    @method()
    def Activate(self, x: DBusInt32, y: DBusInt32) -> None:
        self.send_command(
            protocol.ActivateCmd(key=self.item_key, x=int(x), y=int(y))
        )

    @method()
    def SecondaryActivate(self, x: DBusInt32, y: DBusInt32) -> None:
        self.send_command(
            protocol.SecondaryActivateCmd(key=self.item_key, x=int(x), y=int(y))
        )

    @method()
    def ContextMenu(self, x: DBusInt32, y: DBusInt32) -> None:
        self.send_command(
            protocol.ContextMenuCmd(key=self.item_key, x=int(x), y=int(y))
        )

    @method()
    def Scroll(self, delta: DBusInt32, orientation: DBusStr) -> None:
        self.send_command(
            protocol.ScrollCmd(
                key=self.item_key,
                delta=int(delta),
                orientation=str(orientation),
            )
        )

    @method()
    def ProvideXdgActivationToken(self, token: DBusStr) -> None:
        self.send_command(
            protocol.ProvideTokenCmd(key=self.item_key, token=str(token))
        )

    @dbus_signal()
    def NewTitle(self) -> None:
        return None

    @dbus_signal()
    def NewIcon(self) -> None:
        return None

    @dbus_signal()
    def NewAttentionIcon(self) -> None:
        return None

    @dbus_signal()
    def NewOverlayIcon(self) -> None:
        return None

    @dbus_signal()
    def NewToolTip(self) -> None:
        return None

    @dbus_signal()
    def NewStatus(self, status: str) -> DBusStr:
        return status


# ------------------------------------------------------------------------------
# Host-exported com.canonical.dbusmenu interface
# ------------------------------------------------------------------------------


class HostDbusMenuInterface(ServiceInterface):
    """Host-side com.canonical.dbusmenu proxy forwarding events to the guest."""

    def __init__(
        self,
        item_key: str,
        *,
        send_command: Callable[[protocol.TrayHostCommand], None],
        revision: int = 1,
        root: protocol.MenuNodeWire | None = None,
    ) -> None:
        super().__init__(DBUSMENU_IFACE)
        self.item_key = item_key
        self.send_command = send_command
        self.revision = int(revision)
        self.root = (
            root
            if root is not None
            else protocol.MenuNodeWire(
                id=0,
                props={
                    "children-display": protocol.DbusVariantWire(t="s", v="submenu")
                },
                children=[],
            )
        )

    def update_menu(self, menu: protocol.MenuLayoutWire | None) -> None:
        if menu is None:
            return
        self.revision = int(menu.revision)
        self.root = menu.root
        self.LayoutUpdated(self.revision & 0xFFFFFFFF, 0)

    def _node_props(
        self,
        node: protocol.MenuNodeWire,
        property_names: Sequence[str] | None,
    ) -> dict[str, Variant]:
        props: dict[str, Variant] = {}
        wanted = set(property_names) if property_names else None
        for name, wire in node.props.items():
            if wanted is not None and name not in wanted:
                continue
            props[name] = wire_variant_to_dbus(wire)
        return props

    def _node_tuple(
        self,
        node: protocol.MenuNodeWire,
        property_names: Sequence[str] | None,
        depth: int,
    ) -> DBusMenuNodeTuple:
        props = self._node_props(node, property_names)
        children: list[Variant] = []
        if depth != 0:
            next_depth = depth - 1 if depth > 0 else -1
            for child in node.children:
                children.append(
                    Variant(
                        "(ia{sv}av)",
                        self._node_tuple(child, property_names, next_depth),
                    )
                )
        return (int(node.id), props, children)

    @dbus_property(access=PropertyAccess.READ)
    def Version(self) -> DBusUInt32:
        return 3

    @dbus_property(access=PropertyAccess.READ)
    def TextDirection(self) -> DBusStr:
        return "ltr"

    @dbus_property(access=PropertyAccess.READ)
    def Status(self) -> DBusStr:
        return "normal"

    @dbus_property(access=PropertyAccess.READ)
    def IconThemePath(self) -> DBusStrList:
        return []

    @method()
    def GetLayout(
        self,
        parent_id: DBusInt32,
        recursion_depth: DBusInt32,
        property_names: DBusStrList,
    ) -> DBusMenuLayout:
        target = find_menu_node(self.root, int(parent_id))
        if target is None:
            target = self.root
        wanted = list(property_names) if property_names else None
        return (
            self.revision & 0xFFFFFFFF,
            self._node_tuple(target, wanted, int(recursion_depth)),
        )

    @method()
    def GetGroupProperties(
        self,
        ids: DBusInt32List,
        property_names: DBusStrList,
    ) -> DBusGroupProperties:
        wanted = list(property_names) if property_names else None
        result: list[tuple[int, dict[str, Variant]]] = []
        for requested_id in ids or []:
            node = find_menu_node(self.root, int(requested_id))
            if node is not None:
                result.append((int(node.id), self._node_props(node, wanted)))
        return result

    @method()
    def GetProperty(self, item_id: DBusInt32, name: DBusStr) -> DBusVariant:
        node = find_menu_node(self.root, int(item_id))
        if node is not None:
            wire = node.props.get(str(name))
            if wire is not None:
                return wire_variant_to_dbus(wire)
        return Variant("s", "")

    @method()
    def Event(
        self,
        id: DBusInt32,
        eventId: DBusStr,
        data: DBusVariant,
        timestamp: DBusUInt32,
    ) -> None:
        event = str(eventId)
        if event not in MENU_EVENT_IDS:
            return None
        self.send_command(
            protocol.MenuEventCmd(
                key=self.item_key,
                menu_id=int(id),
                event_id=cast(MenuEventId, event),
                timestamp=int(timestamp) & 0xFFFFFFFF,
            )
        )
        return None

    @method()
    def EventGroup(self, events: DBusEventGroupInput) -> DBusInt32List:
        for raw_event in events or []:
            try:
                item_id = int(raw_event[0])
                event = str(raw_event[1])
                timestamp = int(raw_event[3])
            except (IndexError, TypeError, ValueError):
                continue
            if event not in MENU_EVENT_IDS:
                continue
            self.send_command(
                protocol.MenuEventCmd(
                    key=self.item_key,
                    menu_id=item_id,
                    event_id=cast(MenuEventId, event),
                    timestamp=timestamp & 0xFFFFFFFF,
                )
            )
        return []

    @method()
    def AboutToShow(self, id: DBusInt32) -> DBusBool:
        self.send_command(protocol.AboutToShowCmd(key=self.item_key, menu_id=int(id)))
        return False

    @method()
    def AboutToShowGroup(self, ids: DBusInt32List) -> DBusAboutToShowGroupOutput:
        for requested_id in ids or []:
            self.send_command(
                protocol.AboutToShowCmd(
                    key=self.item_key,
                    menu_id=int(requested_id),
                )
            )
        return ([], [])

    @dbus_signal()
    def LayoutUpdated(self, revision: int, parent: int) -> DBusLayoutUpdated:
        return (revision, parent)

    @dbus_signal()
    def ItemsPropertiesUpdated(
        self,
        updated_props: Any,
        removed_props: Any,
    ) -> DBusItemsPropertiesUpdated:
        return (updated_props, removed_props)


# ------------------------------------------------------------------------------
# Proxied guest tray item (one private session D-Bus connection per item)
# ------------------------------------------------------------------------------


class ProxiedTrayItem:
    _counter = 0

    def __init__(
        self,
        item_key: str,
        state: protocol.TrayItemStateWire,
        menu: protocol.MenuLayoutWire | None,
        *,
        send_command: Callable[[protocol.TrayHostCommand], None],
        icon_cache: IconCacheManager,
        vm_label: str,
        bus_factory: Callable[[], Any],
        call_timeout: float = DBUS_CALL_TIMEOUT_SEC,
    ) -> None:
        self.item_key = item_key
        self.send_command = send_command
        self.icon_cache = icon_cache
        self.vm_label = vm_label
        self._bus_factory = bus_factory
        self.call_timeout = call_timeout
        self._initial_state = state
        self._initial_menu = menu
        self.bus: Any = None
        self.bus_name = ""
        self.sni: HostSNIInterface | None = None
        self.menu: HostDbusMenuInterface | None = None

    async def start(self) -> None:
        self.bus = await _maybe_await(self._bus_factory())
        ProxiedTrayItem._counter += 1
        self.bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-{ProxiedTrayItem._counter}"
        with contextlib.suppress(Exception):
            await _maybe_await(self.bus.request_name(self.bus_name))
        self.sni = HostSNIInterface(
            self.item_key,
            self._initial_state,
            send_command=self.send_command,
            icon_cache=self.icon_cache,
            vm_label=self.vm_label,
        )
        self.menu = HostDbusMenuInterface(
            self.item_key,
            send_command=self.send_command,
        )
        self.bus.export(SNI_OBJ_PATH, self.sni)
        self.bus.export(MENU_OBJ_PATH, self.menu)
        if self._initial_menu is not None:
            self.menu.update_menu(self._initial_menu)
        await self._register_with_host_watcher()

    async def _register_with_host_watcher(self) -> None:
        if self.bus is None:
            return
        for destination in (SNW_BUS_NAME, SNW_BUS_NAME_FDO):
            message = Message(
                destination=destination,
                path=SNW_OBJ_PATH,
                interface=SNW_IFACE,
                member="RegisterStatusNotifierItem",
                signature="s",
                body=[self.bus_name],
            )
            try:
                reply = await asyncio.wait_for(
                    _maybe_await(self.bus.call(message)),
                    timeout=self.call_timeout,
                )
            except (asyncio.TimeoutError, TimeoutError):
                continue
            except Exception:
                continue
            if getattr(reply, "message_type", None) == MessageType.METHOD_RETURN:
                return
        _log_warn(
            f"Failed to register tray item {self.item_key} with host StatusNotifierWatcher"
        )

    async def close(self) -> None:
        bus = self.bus
        if bus is None:
            return
        self.bus = None
        unexport = getattr(bus, "unexport", None)
        if callable(unexport):
            for path in (SNI_OBJ_PATH, MENU_OBJ_PATH):
                with contextlib.suppress(Exception):
                    unexport(path)
        disconnect = getattr(bus, "disconnect", None)
        if callable(disconnect):
            with contextlib.suppress(Exception):
                await _maybe_await(disconnect())


# ------------------------------------------------------------------------------
# AF_VSOCK listener and process/socket teardown helpers (SEC-1 / BUG-9)
# ------------------------------------------------------------------------------


class AFVsockListener:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    @classmethod
    def bind(cls, port: int) -> "AFVsockListener":
        sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((VMADDR_CID_ANY, port))
            sock.listen(4)
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        return cls(sock)

    async def accept(self) -> tuple[Any, int]:
        loop = asyncio.get_running_loop()
        conn, address = await loop.sock_accept(self._sock)
        with contextlib.suppress(OSError):
            conn.setblocking(False)
        peer_cid = -1
        if isinstance(address, tuple) and address:
            with contextlib.suppress(TypeError, ValueError):
                peer_cid = int(address[0])
        return conn, peer_cid

    def close(self) -> None:
        _close_socket(self._sock)


def _close_socket(sock: Any) -> None:
    shutdown = getattr(sock, "shutdown", None)
    if callable(shutdown):
        with contextlib.suppress(OSError):
            shutdown(socket.SHUT_RDWR)
    close = getattr(sock, "close", None)
    if callable(close):
        with contextlib.suppress(OSError):
            close()


def _close_listener(listener: Any) -> None:
    close = getattr(listener, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


async def _terminate_handle(handle: Any) -> None:
    if handle is None:
        return
    if isinstance(handle, asyncio.subprocess.Process):
        if handle.stdin is not None:
            with contextlib.suppress(Exception):
                handle.stdin.close()
        with contextlib.suppress(ProcessLookupError, OSError):
            handle.terminate()
        try:
            await asyncio.wait_for(handle.wait(), timeout=2.0)
        except (asyncio.TimeoutError, TimeoutError):
            with contextlib.suppress(ProcessLookupError, OSError):
                handle.kill()
            with contextlib.suppress(Exception):
                await handle.wait()
        except Exception:
            pass
        return
    if isinstance(handle, subprocess.Popen):
        with contextlib.suppress(Exception):
            handle.terminate()
        try:
            await asyncio.to_thread(handle.wait, 2.0)
        except Exception:
            with contextlib.suppress(Exception):
                handle.kill()
            with contextlib.suppress(Exception):
                await asyncio.to_thread(handle.wait)
        return
    terminate = getattr(handle, "terminate", None)
    if callable(terminate):
        with contextlib.suppress(Exception):
            await _maybe_await(terminate())
    close = getattr(handle, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            await _maybe_await(close())


# ------------------------------------------------------------------------------
# Host tray bridge orchestrator
# ------------------------------------------------------------------------------


class HostTrayBridge:
    """Coordinates guest wire sessions, host SNI/menu mirrors, and notifications."""

    def __init__(
        self,
        cfg: RuntimeConfig,
        *,
        paths: HostPaths | None = None,
        transport: Any | None = None,
        host_bus: Any | None = None,
        bus_address: str | None = None,
        item_bus_factory: Callable[[], Any] | None = None,
        icon_cache: IconCacheManager | None = None,
        spawn_process: Callable[..., Any] | None = None,
        listener_factory: Callable[[int], Any] | None = None,
        build_ssh_cmd_fn: Callable[[RuntimeConfig], list[str]] | None = None,
        call_timeout: float = DBUS_CALL_TIMEOUT_SEC,
        accept_timeout: float = TRAY_ACCEPT_TIMEOUT_SEC,
        reconnect_delay: float = TRAY_RECONNECT_DELAY_SEC,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        self.cfg = cfg
        self.paths = paths if paths is not None else resolve_host_paths()
        self._transport = transport
        self._host_bus = host_bus
        self._owns_host_bus = False
        self._bus_address = bus_address
        self._item_bus_factory = item_bus_factory
        self.icon_cache = (
            icon_cache if icon_cache is not None else IconCacheManager(cfg, self.paths)
        )
        self._spawn_process_fn = spawn_process
        self._listener_factory = listener_factory
        self._build_ssh_cmd_fn = build_ssh_cmd_fn
        self.call_timeout = call_timeout
        self.accept_timeout = accept_timeout
        self.reconnect_delay = reconnect_delay
        self.stop_event = stop_event if stop_event is not None else asyncio.Event()

        self.items: dict[str, ProxiedTrayItem] = {}
        self.notif_map: OrderedDict[int, int] = OrderedDict()
        self.exit_code: int = 0

        self._command_queue: asyncio.Queue[bytes] | None = None
        self._event_queue: asyncio.Queue[protocol.TrayGuestEvent] = asyncio.Queue()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._event_worker_task: asyncio.Task[None] | None = None
        self._listener: Any | None = None
        self._active_handle: Any | None = None
        self._started = False
        self._shutdown_done = False

    @property
    def session_active(self) -> bool:
        return self._command_queue is not None

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.icon_cache.prune_stale_instances()
        self.icon_cache.ensure_instance_root()
        self._event_worker_task = asyncio.get_running_loop().create_task(
            self._event_worker()
        )

    async def run(self) -> int:
        await self.start()
        try:
            if self.cfg.mode == "ssh":
                await self._run_ssh_loop()
            else:
                await self._run_vsock_loop()
        finally:
            await self.shutdown()
        return self.exit_code

    async def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.stop_event.set()
        if self._listener is not None:
            _close_listener(self._listener)
            self._listener = None
        if self._active_handle is not None:
            handle = self._active_handle
            self._active_handle = None
            with contextlib.suppress(Exception):
                await _terminate_handle(handle)
        self._command_queue = None
        await self.clear_all_items()
        if self._event_worker_task is not None:
            self._event_worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._event_worker_task
            self._event_worker_task = None
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if self._owns_host_bus and self._host_bus is not None:
            with contextlib.suppress(Exception):
                await _maybe_await(self._host_bus.disconnect())
            self._host_bus = None
            self._owns_host_bus = False
        self.icon_cache.cleanup()

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _sleep_or_stop(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(self.stop_event.wait(), timeout=delay)

    # -- dependency resolution (lazy Stream A imports) -------------------------

    def _resolve_transport(self) -> Any:
        if self._transport is None:
            base_module = importlib.import_module("wayport.transport.base")
            self._transport = base_module.create_control_transport(
                self.cfg,
                paths=self.paths,
            )
        return self._transport

    def _ssh_base_cmd(self) -> list[str]:
        if self._build_ssh_cmd_fn is not None:
            return list(self._build_ssh_cmd_fn(self.cfg))
        ssh_module = importlib.import_module("wayport.ssh")
        return list(
            ssh_module.build_ssh_base_cmd(
                self.cfg,
                paths=self.paths,
                use_control_master=False,
            )
        )

    async def _ensure_guest_ready(self) -> None:
        transport = self._resolve_transport()
        await _maybe_await(transport.ensure_guest_ready())

    async def _remote_wayport_command(self) -> list[str]:
        transport = self._resolve_transport()
        result = await _maybe_await(transport.remote_wayport_command())
        return [str(part) for part in result]

    async def _resolve_expected_cid(self) -> int:
        if self.cfg.vsock_cid is not None:
            return int(self.cfg.vsock_cid)
        transport = self._resolve_transport()
        if hasattr(transport, "_ping_cache"):
            transport._ping_cache = None
        result = await _maybe_await(transport.resolve_expected_vsock_cid())
        return int(result)

    # -- host bus & notifications (BUG-9 replaces_id mapping) ------------------

    async def _get_host_bus(self) -> Any:
        if self._host_bus is None:
            bus = MessageBus(bus_type=BusType.SESSION, bus_address=self._bus_address)
            self._host_bus = await bus.connect()
            self._owns_host_bus = True
        return self._host_bus

    async def _call_bus(self, bus: Any, message: Message) -> Any:
        result = bus.call(message)
        if inspect.isawaitable(result):
            return await asyncio.wait_for(result, timeout=self.call_timeout)
        return result

    async def forward_notification(self, ev: protocol.NotificationWireEvent) -> None:
        host_replaces_id = 0
        if ev.replaces_id > 0:
            host_replaces_id = self.notif_map.get(ev.replaces_id, 0)
        app_label = (
            f"{ev.app_name} [{self.cfg.vm_label}]"
            if ev.app_name
            else f"Wayport [{self.cfg.vm_label}]"
        )
        message = Message(
            destination=NOTIF_BUS_NAME,
            path=NOTIF_OBJ_PATH,
            interface=NOTIF_IFACE,
            member="Notify",
            signature="susssasa{sv}i",
            body=[
                app_label,
                int(host_replaces_id) & 0xFFFFFFFF,
                ev.app_icon,
                ev.summary,
                ev.body,
                [],
                {},
                int(ev.timeout),
            ],
        )
        try:
            bus = await self._get_host_bus()
            reply = await self._call_bus(bus, message)
        except (asyncio.TimeoutError, TimeoutError):
            _log_warn("Timed out forwarding notification to host")
            return
        except Exception as exc:
            _log_warn(f"Failed to forward notification to host: {exc}")
            return
        if (
            reply is not None
            and getattr(reply, "message_type", None) == MessageType.METHOD_RETURN
        ):
            body = getattr(reply, "body", None) or []
            if body:
                host_id = int(body[0]) & 0xFFFFFFFF
                self.notif_map[ev.id] = host_id
                self.notif_map.move_to_end(ev.id)
                while len(self.notif_map) > NOTIF_MAP_MAX_ENTRIES:
                    self.notif_map.popitem(last=False)

    # -- guest event handling --------------------------------------------------

    def send_command(self, command: protocol.TrayHostCommand) -> None:
        queue = self._command_queue
        if queue is None:
            return
        with contextlib.suppress(Exception):
            queue.put_nowait(protocol.encode_jsonl(command))

    async def handle_guest_event(self, ev: protocol.TrayGuestEvent) -> None:
        if isinstance(ev, protocol.NotificationWireEvent):
            await self.forward_notification(ev)
            return
        if isinstance(ev, protocol.TrayItemAddedEvent):
            await self._handle_item_added(ev)
            return
        if isinstance(ev, protocol.TrayItemUpdatedEvent):
            item = self.items.get(ev.key)
            if item is not None and item.sni is not None:
                item.sni.apply_state(ev.state, emit_signals=True)
            return
        if isinstance(ev, protocol.TrayMenuUpdatedEvent):
            item = self.items.get(ev.key)
            if item is not None and item.menu is not None:
                item.menu.update_menu(ev.menu)
            return
        if isinstance(ev, protocol.TrayItemRemovedEvent):
            await self._remove_item(ev.key)

    async def _default_item_bus(self) -> Any:
        bus = MessageBus(bus_type=BusType.SESSION, bus_address=self._bus_address)
        return await bus.connect()

    async def _handle_item_added(self, ev: protocol.TrayItemAddedEvent) -> None:
        existing = self.items.pop(ev.key, None)
        if existing is not None:
            await existing.close()
        factory: Callable[[], Any] = (
            self._item_bus_factory
            if self._item_bus_factory is not None
            else self._default_item_bus
        )
        item = ProxiedTrayItem(
            ev.key,
            ev.state,
            ev.menu,
            send_command=self.send_command,
            icon_cache=self.icon_cache,
            vm_label=self.cfg.vm_label,
            bus_factory=factory,
            call_timeout=self.call_timeout,
        )
        await item.start()
        self.items[ev.key] = item
        _log_info(
            f"Mirrored VM tray icon ({self.cfg.mode}): "
            f"'{ev.state.Title or ev.state.Id}' ({ev.key})"
        )

    async def _remove_item(self, key: str) -> None:
        item = self.items.pop(key, None)
        if item is not None:
            await item.close()
            _log_info(f"Removed VM tray icon from host: {key}")

    async def clear_all_items(self) -> None:
        items = list(self.items.values())
        self.items.clear()
        for item in items:
            with contextlib.suppress(Exception):
                await item.close()

    async def _event_worker(self) -> None:
        while True:
            ev = await self._event_queue.get()
            try:
                if isinstance(ev, protocol.NotificationWireEvent):
                    self._spawn_task(self.forward_notification(ev))
                else:
                    await self.handle_guest_event(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_warn(f"Failed to handle guest tray event: {exc}")
            finally:
                self._event_queue.task_done()

    async def _drain_events(self) -> None:
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(self._event_queue.join(), timeout=1.0)

    # -- stream/socket session I/O ---------------------------------------------

    async def _drain_stream(self, stream: Any, *, log_lines: bool) -> None:
        if stream is None:
            return
        try:
            while True:
                line = await stream.readline()
                if not line:
                    return
                if log_lines:
                    text = line.decode("utf-8", errors="replace").rstrip()
                    if text:
                        _log_warn(f"[guest] {text}")
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    async def _socket_command_writer(
        self,
        sock: Any,
        queue: asyncio.Queue[bytes],
    ) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                data = await queue.get()
                await loop.sock_sendall(sock, data)
        except asyncio.CancelledError:
            return
        except OSError:
            _close_socket(sock)
            return

    async def _socket_event_reader(self, sock: Any) -> None:
        loop = asyncio.get_running_loop()
        buffer = bytearray()
        try:
            while True:
                chunk = await loop.sock_recv(sock, 65536)
                if not chunk:
                    return
                buffer.extend(chunk)
                while True:
                    newline = buffer.find(b"\n")
                    if newline < 0:
                        break
                    line = bytes(buffer[:newline])
                    del buffer[: newline + 1]
                    ev = decode_guest_event_line(line)
                    if ev is not None:
                        self._event_queue.put_nowait(ev)
                if len(buffer) > MAX_WIRE_LINE_BYTES:
                    return
        except asyncio.CancelledError:
            return
        except OSError:
            return

    async def _stdio_command_writer(
        self,
        stream: Any,
        queue: asyncio.Queue[bytes],
    ) -> None:
        try:
            while True:
                data = await queue.get()
                stream.write(data)
                await stream.drain()
        except asyncio.CancelledError:
            return
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    async def _stdio_event_reader(self, stream: Any) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    return
                ev = decode_guest_event_line(line)
                if ev is not None:
                    self._event_queue.put_nowait(ev)
        except asyncio.CancelledError:
            return
        except (OSError, ValueError):
            return

    async def _run_socket_session(self, sock: Any) -> None:
        with contextlib.suppress(AttributeError, OSError):
            sock.setblocking(False)
        queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._command_queue = queue
        writer_task = asyncio.create_task(self._socket_command_writer(sock, queue))
        reader_task = asyncio.create_task(self._socket_event_reader(sock))
        stop_task = asyncio.create_task(self.stop_event.wait())
        try:
            await asyncio.wait(
                {reader_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            self._command_queue = None
            for task in (reader_task, stop_task):
                if not task.done():
                    task.cancel()
            writer_task.cancel()
            await asyncio.gather(
                reader_task,
                stop_task,
                writer_task,
                return_exceptions=True,
            )

    async def _run_stdio_session(self, proc: Any) -> None:
        stdin = getattr(proc, "stdin", None)
        stdout = getattr(proc, "stdout", None)
        if stdin is None or stdout is None:
            raise RuntimeError("SSH tray child has no stdio pipes")
        queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._command_queue = queue
        writer_task = asyncio.create_task(self._stdio_command_writer(stdin, queue))
        reader_task = asyncio.create_task(self._stdio_event_reader(stdout))
        stop_task = asyncio.create_task(self.stop_event.wait())
        try:
            await asyncio.wait(
                {reader_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            self._command_queue = None
            for task in (reader_task, stop_task):
                if not task.done():
                    task.cancel()
            writer_task.cancel()
            await asyncio.gather(
                reader_task,
                stop_task,
                writer_task,
                return_exceptions=True,
            )

    # -- guest session workers -------------------------------------------------

    async def _spawn(self, *args: Any, **kwargs: Any) -> Any:
        if self._spawn_process_fn is not None:
            result = self._spawn_process_fn(*args, **kwargs)
        else:
            result = asyncio.create_subprocess_exec(*args, **kwargs)
        return await _maybe_await(result)

    async def _start_guest_trigger(self) -> Any:
        if self.cfg.mode == "hybrid":
            await self._ensure_guest_ready()
            remote_cmd = await self._remote_wayport_command()
            ssh_base = self._ssh_base_cmd()
            remote_args = [
                "guest",
                "tray-agent",
                "--vsock",
                str(self.cfg.vsock_tray_port),
            ]
            if self.cfg.debug:
                remote_args.append("--debug")
            remote_command = _format_remote_ssh_command(remote_cmd, remote_args)
            cmd = [*ssh_base, remote_command]
            proc = await self._spawn(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            self._spawn_task(
                self._drain_stream(getattr(proc, "stdout", None), log_lines=False)
            )
            self._spawn_task(
                self._drain_stream(getattr(proc, "stderr", None), log_lines=True)
            )
            return proc
        await self._ensure_guest_ready()
        transport = self._resolve_transport()
        result = transport.start_tray_session(
            vsock_port=self.cfg.vsock_tray_port,
            debug=self.cfg.debug,
        )
        return await _maybe_await(result)

    async def _start_ssh_agent(self) -> Any:
        await self._ensure_guest_ready()
        remote_cmd = await self._remote_wayport_command()
        ssh_base = self._ssh_base_cmd()
        remote_args = ["guest", "tray-agent", "--stdio"]
        if self.cfg.debug:
            remote_args.append("--debug")
        remote_command = _format_remote_ssh_command(remote_cmd, remote_args)
        cmd = [*ssh_base, remote_command]
        proc = await self._spawn(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._spawn_task(
            self._drain_stream(getattr(proc, "stderr", None), log_lines=True)
        )
        return proc

    async def _accept_one(self, listener: Any) -> tuple[Any, int]:
        return cast(tuple[Any, int], await _maybe_await(listener.accept()))

    async def _accept_verified(self, listener: Any, expected_cid: int) -> Any | None:
        while not self.stop_event.is_set():
            accept_task = asyncio.create_task(self._accept_one(listener))
            stop_task = asyncio.create_task(self.stop_event.wait())
            accepted: tuple[Any, int] | None = None
            try:
                done, pending = await asyncio.wait(
                    {accept_task, stop_task},
                    timeout=self.accept_timeout,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if accept_task in done and not accept_task.cancelled():
                    exc = accept_task.exception()
                    if exc is not None:
                        _log_warn(f"Tray accept failed: {exc}")
                    else:
                        accepted = accept_task.result()
            finally:
                for task in (accept_task, stop_task):
                    if not task.done():
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
            if self.stop_event.is_set():
                if accepted is not None:
                    _close_socket(accepted[0])
                return None
            if accepted is None:
                return None
            conn, peer_cid = accepted
            if int(peer_cid) != int(expected_cid):
                _log_warn(
                    f"Rejected unauthorized AF_VSOCK tray connection from guest CID "
                    f"{peer_cid} (expected {expected_cid})."
                )
                _close_socket(conn)
                continue
            return conn
        return None

    async def _open_listener(self) -> Any | None:
        if self._listener_factory is not None:
            result = self._listener_factory(self.cfg.vsock_tray_port)
            return await _maybe_await(result)
        try:
            return AFVsockListener.bind(self.cfg.vsock_tray_port)
        except OSError as exc:
            _log_warn(
                f"Cannot bind host AF_VSOCK port {self.cfg.vsock_tray_port}: {exc}. "
                "Another wayport-tray-*.service may already use this port "
                "(stop it or pass --tray-port <PORT>)."
            )
            return None

    async def _run_vsock_loop(self) -> None:
        if self.cfg.mode == "vsock" and self.cfg.vsock_cid is None:
            _log_warn(
                "Pure vsock mode requires a static guest AF_VSOCK CID; "
                "pass --cid <N> or set cid in config."
            )
            self.exit_code = 1
            return
        _log_info(
            f"Listening on host AF_VSOCK (CID ANY, port {self.cfg.vsock_tray_port}, "
            f"mode={self.cfg.mode})..."
        )
        listener = await self._open_listener()
        if listener is None:
            self.exit_code = 1
            return
        self._listener = listener
        try:
            while not self.stop_event.is_set():
                try:
                    expected_cid = await self._resolve_expected_cid()
                except Exception as exc:
                    if self.stop_event.is_set():
                        break
                    _log_warn(f"Waiting for guest AF_VSOCK CID resolution: {exc}")
                    await self._sleep_or_stop(self.reconnect_delay)
                    continue
                handle: Any | None = None
                conn: Any | None = None
                try:
                    handle = await self._start_guest_trigger()
                    self._active_handle = handle
                    conn = await self._accept_verified(listener, expected_cid)
                    if conn is None:
                        if not self.stop_event.is_set():
                            _log_warn(
                                "Timed out waiting for guest AF_VSOCK tray connection."
                            )
                    else:
                        _log_info("Accepted AF_VSOCK tray connection from guest")
                        await self._run_socket_session(conn)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    _log_warn(f"VSOCK tray session ended: {exc}")
                finally:
                    self._command_queue = None
                    if conn is not None:
                        _close_socket(conn)
                    await _terminate_handle(handle)
                    self._active_handle = None
                    await self._drain_events()
                    await self.clear_all_items()
                if self.stop_event.is_set():
                    break
                await self._sleep_or_stop(self.reconnect_delay)
        finally:
            _close_listener(listener)
            self._listener = None

    async def _run_ssh_loop(self) -> None:
        _log_info(f"Starting pure-SSH stdio tray bridge for '{self.cfg.vm_target}'...")
        while not self.stop_event.is_set():
            proc: Any | None = None
            try:
                proc = await self._start_ssh_agent()
                self._active_handle = proc
                await self._run_stdio_session(proc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_warn(f"SSH tray session ended: {exc}")
            finally:
                self._command_queue = None
                await _terminate_handle(proc)
                self._active_handle = None
                await self._drain_events()
                await self.clear_all_items()
            if self.stop_event.is_set():
                break
            await self._sleep_or_stop(self.reconnect_delay)


# ------------------------------------------------------------------------------
# Public entrypoints
# ------------------------------------------------------------------------------


async def async_run_host_tray_daemon(
    cfg: RuntimeConfig,
    *,
    transport: Any | None = None,
    paths: HostPaths | None = None,
    build_ssh_cmd_fn: Callable[[RuntimeConfig], list[str]] | None = None,
    stop_event: asyncio.Event | None = None,
    install_signal_handlers: bool = True,
    bus_address: str | None = None,
    host_bus: Any | None = None,
    item_bus_factory: Callable[[], Any] | None = None,
    spawn_process: Callable[..., Any] | None = None,
    listener_factory: Callable[[int], Any] | None = None,
    accept_timeout: float = TRAY_ACCEPT_TIMEOUT_SEC,
    reconnect_delay: float = TRAY_RECONNECT_DELAY_SEC,
    call_timeout: float = DBUS_CALL_TIMEOUT_SEC,
) -> int:
    resolved_paths = paths if paths is not None else resolve_host_paths()
    icon_cache = IconCacheManager(cfg, resolved_paths)
    icon_cache.prune_stale_instances()
    bridge = HostTrayBridge(
        cfg,
        paths=resolved_paths,
        transport=transport,
        host_bus=host_bus,
        bus_address=bus_address,
        item_bus_factory=item_bus_factory,
        icon_cache=icon_cache,
        spawn_process=spawn_process,
        listener_factory=listener_factory,
        build_ssh_cmd_fn=build_ssh_cmd_fn,
        call_timeout=call_timeout,
        accept_timeout=accept_timeout,
        reconnect_delay=reconnect_delay,
        stop_event=stop_event,
    )
    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    if install_signal_handlers:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, bridge.stop_event.set)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
    try:
        return await bridge.run()
    finally:
        for sig in installed_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)


def run_host_tray_daemon(
    cfg: RuntimeConfig,
    *,
    transport: Any | None = None,
    paths: HostPaths | None = None,
    build_ssh_cmd_fn: Callable[[RuntimeConfig], list[str]] | None = None,
) -> int:
    try:
        return asyncio.run(
            async_run_host_tray_daemon(
                cfg,
                transport=transport,
                paths=paths,
                build_ssh_cmd_fn=build_ssh_cmd_fn,
            )
        )
    except KeyboardInterrupt:
        return 0
