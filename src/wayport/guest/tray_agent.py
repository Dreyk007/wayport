# SPDX-License-Identifier: GPL-3.0-or-later
"""Async dbus-fast guest StatusNotifierItem, notifications, and screensaver agent."""

import asyncio
import base64
import contextlib
import hashlib
import json
import os
import re
import signal
import socket
import stat
import sys
import time
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Protocol, cast

from dbus_fast import (
    BusType,
    Message,
    MessageFlag,
    MessageType,
    NameFlag,
    PropertyAccess,
    RequestNameReply,
    Variant,
)
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import (
    DBusBool,
    DBusDict,
    DBusInt32,
    DBusSignature,
    DBusStr,
    DBusUInt32,
)
from dbus_fast.service import ServiceInterface, dbus_property, method
from dbus_fast.service import signal as dbus_signal

from wayport import __version__, protocol
from wayport.constants import (
    ICON_SEARCH_DIRS,
    IGNORED_GUEST_PROCS,
    IGNORED_TRAY_IDS,
    TRAY_MAX_ICON_BYTES,
    TRAY_MAX_PIXMAP_BYTES,
    TRAY_MAX_PIXMAP_DIMENSION,
    TRAY_MAX_THEME_FILES,
    TRAY_QUIT_WATCHDOG_DELAY_SEC,
    TRAY_QUIT_WINDOW_SEC,
    TRAY_SCAN_INTERVAL_MS,
    VMADDR_CID_HOST,
    ProtocolError,
)

# ------------------------------------------------------------------------------
# Constants and D-Bus identifiers
# ------------------------------------------------------------------------------

DBUS_CALL_TIMEOUT_SEC: float = 1.5
TRAY_SCAN_INTERVAL_SEC: float = TRAY_SCAN_INTERVAL_MS / 1000.0
MAX_WIRE_LINE_BYTES: int = 64 * 1024 * 1024
MAX_PIXMAP_DIMENSION: int = TRAY_MAX_PIXMAP_DIMENSION
THEME_ICON_EXTENSIONS: frozenset[str] = frozenset({".png", ".svg", ".xpm"})

SNI_IFACE = "org.kde.StatusNotifierItem"
SNI_IFACE_FDO = "org.freedesktop.StatusNotifierItem"
SNW_IFACE = "org.kde.StatusNotifierWatcher"
SNW_IFACE_FDO = "org.freedesktop.StatusNotifierWatcher"
SNW_BUS_NAME = "org.kde.StatusNotifierWatcher"
SNW_BUS_NAME_FDO = "org.freedesktop.StatusNotifierWatcher"
SNW_OBJ_PATH = "/StatusNotifierWatcher"
DBUSMENU_IFACE = "com.canonical.dbusmenu"
NOTIF_BUS_NAME = "org.freedesktop.Notifications"
NOTIF_IFACE = "org.freedesktop.Notifications"
NOTIF_OBJ_PATH = "/org/freedesktop/Notifications"
SCREENSAVER_BUS_NAME = "org.freedesktop.ScreenSaver"
SCREENSAVER_IFACE = "org.freedesktop.ScreenSaver"
SCREENSAVER_PATHS: tuple[str, ...] = ("/ScreenSaver", "/org/freedesktop/ScreenSaver")
DBUS_SERVICE_NAME = "org.freedesktop.DBus"
DBUS_SERVICE_PATH = "/org/freedesktop/DBus"
DBUS_SERVICE_IFACE = "org.freedesktop.DBus"
PROPS_IFACE = "org.freedesktop.DBus.Properties"

SNI_UPDATE_SIGNALS: frozenset[str] = frozenset({
    "NewTitle",
    "NewIcon",
    "NewAttentionIcon",
    "NewOverlayIcon",
    "NewToolTip",
    "NewStatus",
})
MENU_UPDATE_SIGNALS: frozenset[str] = frozenset({"LayoutUpdated", "ItemsPropertiesUpdated"})
MENU_EVENT_IDS: frozenset[str] = frozenset({"clicked", "opened", "closed", "hovered"})
QUIT_LABEL_KEYWORDS: frozenset[str] = frozenset({
    "quit",
    "exit",
    "close",
    "выход",
    "выйти",
    "закрыть",
})
QUIT_WATCHDOG_HELPER_TOKENS: tuple[str, ...] = (
    "wayport-wrapper",
    "waypipe",
    "wayport-tray-agent",
    "tray-agent",
    "wayport-daemon",
    "guest wrapper",
    "guest daemon",
)
NAME_OWNER_CHANGED_RULE = (
    "type='signal',sender='org.freedesktop.DBus',path='/org/freedesktop/DBus',"
    "interface='org.freedesktop.DBus',member='NameOwnerChanged'"
)
WATCHER_SIGNAL_RULES: tuple[str, ...] = (
    f"type='signal',interface='{SNW_IFACE}'",
    f"type='signal',interface='{SNW_IFACE_FDO}'",
)

DBusStrList = Annotated[list[str], DBusSignature("as")]
DBusTwoUInt32 = Annotated[tuple[int, int], DBusSignature("uu")]
DBusUInt32Str = Annotated[tuple[int, str], DBusSignature("us")]
DBusServerInfo = Annotated[tuple[str, str, str, str], DBusSignature("ssss")]


def _log_stderr(message: str) -> None:
    try:
        sys.stderr.write(f"[GUEST-TRAY-AGENT] {message}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


# ------------------------------------------------------------------------------
# D-Bus variant <-> DbusVariantWire conversion
# ------------------------------------------------------------------------------


def dbus_variant_to_wire(value: Any) -> protocol.DbusVariantWire:
    """Converts a dbus-fast Variant (or plain value) to a full-width wire variant."""
    if isinstance(value, Variant):
        try:
            return _variant_parts_to_wire(str(value.signature), value.value)
        except (TypeError, ValueError, OverflowError):
            return protocol.DbusVariantWire(t="s", v=str(value.value))
    return _plain_value_to_wire(value)


def _variant_parts_to_wire(signature: str, raw: Any) -> protocol.DbusVariantWire:
    if signature == "b":
        return protocol.DbusVariantWire(t="b", v=bool(raw))
    if signature in ("i", "n", "h"):
        return protocol.DbusVariantWire(t="i", v=int(raw))
    if signature in ("u", "q", "y"):
        return protocol.DbusVariantWire(t="u", v=int(raw) & 0xFFFFFFFF)
    if signature == "x":
        return protocol.DbusVariantWire(t="x", v=int(raw))
    if signature == "t":
        return protocol.DbusVariantWire(t="t", v=int(raw) & 0xFFFFFFFFFFFFFFFF)
    if signature == "d":
        return protocol.DbusVariantWire(t="d", v=float(raw))
    if signature in ("s", "o", "g"):
        return protocol.DbusVariantWire(t="s", v=str(raw))
    if signature == "ay":
        return protocol.DbusVariantWire(
            t="ay",
            v=base64.b64encode(bytes(raw)).decode("ascii"),
        )
    if signature == "aas":
        rows = [[str(cell) for cell in row] for row in raw]
        return protocol.DbusVariantWire(t="aas", v=rows)
    return protocol.DbusVariantWire(t="s", v=str(raw))


def _plain_value_to_wire(value: Any) -> protocol.DbusVariantWire:
    if isinstance(value, bool):
        return protocol.DbusVariantWire(t="b", v=value)
    if isinstance(value, int):
        return protocol.DbusVariantWire(t="i", v=value)
    if isinstance(value, float):
        return protocol.DbusVariantWire(t="d", v=value)
    if isinstance(value, (bytes, bytearray)):
        return protocol.DbusVariantWire(
            t="ay",
            v=base64.b64encode(bytes(value)).decode("ascii"),
        )
    if isinstance(value, str):
        return protocol.DbusVariantWire(t="s", v=value)
    if isinstance(value, (list, tuple)):
        try:
            rows = [[str(cell) for cell in row] for row in value]
        except TypeError:
            return protocol.DbusVariantWire(t="s", v=str(value))
        return protocol.DbusVariantWire(t="aas", v=rows)
    return protocol.DbusVariantWire(t="s", v=str(value))


# ------------------------------------------------------------------------------
# SNI state, pixmaps, and dbusmenu serialization
# ------------------------------------------------------------------------------


def serialize_pixmaps(raw_pixmaps: Any) -> list[protocol.PixmapFrame]:
    """Encodes raw a(iiay) SNI pixmaps with size/dimension caps into PixmapFrame."""
    frames: list[protocol.PixmapFrame] = []
    if not raw_pixmaps:
        return frames
    try:
        items = list(raw_pixmaps)
    except TypeError:
        return frames
    for item in items:
        try:
            width = int(item[0])
            height = int(item[1])
            payload = bytes(item[2])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if width <= 0 or height <= 0 or not payload:
            continue
        if width > MAX_PIXMAP_DIMENSION or height > MAX_PIXMAP_DIMENSION:
            continue
        if (
            len(payload) > TRAY_MAX_PIXMAP_BYTES
            or width * height * 4 > TRAY_MAX_PIXMAP_BYTES
        ):
            continue
        if len(payload) < width * height * 4:
            continue
        frames.append(
            protocol.PixmapFrame(
                w=width,
                h=height,
                b64=base64.b64encode(payload).decode("ascii"),
            )
        )
    return frames


def serialize_menu_node(node: Any, *, depth: int = 0) -> protocol.MenuNodeWire:
    """Recursively converts a com.canonical.dbusmenu layout node to MenuNodeWire."""
    if depth > 32:
        raise ValueError("Menu layout exceeds maximum recursion depth")
    if isinstance(node, Variant):
        node = node.value
    if not isinstance(node, (tuple, list)) or len(node) < 2:
        raise ValueError("Invalid dbusmenu node struct")
    item_id = int(node[0])
    raw_props = node[1]
    raw_children = node[2] if len(node) >= 3 else []
    props: dict[str, protocol.DbusVariantWire] = {}
    if isinstance(raw_props, Mapping):
        for key, value in raw_props.items():
            props[str(key)] = dbus_variant_to_wire(value)
    children: list[protocol.MenuNodeWire] = []
    if isinstance(raw_children, (list, tuple)):
        for child in raw_children:
            try:
                children.append(serialize_menu_node(child, depth=depth + 1))
            except (TypeError, ValueError, IndexError):
                continue
    return protocol.MenuNodeWire(id=item_id, props=props, children=children)


def _prop_value(props: Mapping[str, Any], name: str, default: Any = None) -> Any:
    value = props.get(name, default)
    if isinstance(value, Variant):
        return value.value
    return value


def _prop_str(props: Mapping[str, Any], name: str, default: str = "") -> str:
    value = _prop_value(props, name, default)
    if value is None:
        return default
    return str(value)


def _prop_int(props: Mapping[str, Any], name: str, default: int = 0) -> int:
    value = _prop_value(props, name, default)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def build_sni_state(
    raw_props: Mapping[str, Any],
    *,
    theme_files: dict[str, str] | None,
) -> protocol.TrayItemStateWire:
    """Builds a TrayItemStateWire snapshot from org.kde.StatusNotifierItem properties."""
    icon_name = _prop_str(raw_props, "IconName")
    if icon_name and os.path.isabs(icon_name):
        icon_name = Path(icon_name).stem

    menu_path = _prop_str(raw_props, "Menu")
    if menu_path == "/NO_DBUSMENU":
        menu_path = ""

    item_id = _prop_str(raw_props, "Id", "vm-app") or "vm-app"
    raw_title = _prop_str(raw_props, "Title")
    title = raw_title or item_id or "VM App"

    raw_tooltip = _prop_value(raw_props, "ToolTip")
    if isinstance(raw_tooltip, (tuple, list)) and len(raw_tooltip) >= 4:
        tooltip = protocol.ToolTipWire(
            icon_name=str(raw_tooltip[0] or ""),
            pixmaps=serialize_pixmaps(raw_tooltip[1]),
            title=str(raw_tooltip[2] or ""),
            desc=str(raw_tooltip[3] or ""),
        )
    else:
        tooltip = protocol.ToolTipWire(
            icon_name="",
            pixmaps=[],
            title=raw_title or item_id,
            desc="",
        )

    return protocol.TrayItemStateWire(
        Category=_prop_str(raw_props, "Category", "ApplicationStatus") or "ApplicationStatus",
        Id=item_id,
        Title=title,
        Status=_prop_str(raw_props, "Status", "Active") or "Active",
        WindowId=_prop_int(raw_props, "WindowId", 0),
        IconName=icon_name,
        IconPixmap=serialize_pixmaps(_prop_value(raw_props, "IconPixmap")),
        OverlayIconName=_prop_str(raw_props, "OverlayIconName"),
        OverlayIconPixmap=serialize_pixmaps(_prop_value(raw_props, "OverlayIconPixmap")),
        AttentionIconName=_prop_str(raw_props, "AttentionIconName"),
        AttentionIconPixmap=serialize_pixmaps(_prop_value(raw_props, "AttentionIconPixmap")),
        AttentionMovieName=_prop_str(raw_props, "AttentionMovieName"),
        ToolTip=tooltip,
        ItemIsMenu=bool(_prop_value(raw_props, "ItemIsMenu", False)),
        MenuPath=menu_path,
        ThemeFiles=theme_files,
    )


# ------------------------------------------------------------------------------
# Theme file collection with PERF-4 SHA-256 deduplication
# ------------------------------------------------------------------------------


def _system_icon_roots() -> tuple[Path, ...]:
    return (
        Path("/usr/share/icons"),
        Path("/usr/local/share/icons"),
        Path("/usr/share/pixmaps"),
        Path.home() / ".local" / "share" / "icons",
    )


def is_system_icon_dir(theme_dir: Path) -> bool:
    """Returns True when theme_dir lives under a system icon root."""
    try:
        resolved = theme_dir.resolve()
    except OSError:
        return True
    for root in _system_icon_roots():
        try:
            resolved_root = root.resolve()
        except OSError:
            continue
        if resolved == resolved_root or resolved.is_relative_to(resolved_root):
            return True
    return False


def _collect_theme_candidates(
    icon_theme_path: str,
    icon_name: str,
    *,
    max_files: int = TRAY_MAX_THEME_FILES,
    max_icon_bytes: int = TRAY_MAX_ICON_BYTES,
) -> dict[str, Path]:
    """Collects bounded theme icon files, rejecting escaping symlinks and '..' paths."""
    candidates: dict[str, Path] = {}
    if max_files <= 0:
        return candidates

    theme_dir: Path | None = None
    if icon_theme_path:
        try:
            candidate_dir = Path(icon_theme_path)
            if candidate_dir.is_dir() and not is_system_icon_dir(candidate_dir):
                theme_dir = candidate_dir
        except OSError:
            theme_dir = None

    if theme_dir is not None:
        try:
            root_resolved = theme_dir.resolve()
        except OSError:
            root_resolved = theme_dir
        for dirpath, dirnames, filenames in os.walk(theme_dir, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for filename in filenames:
                if len(candidates) >= max_files:
                    break
                file_path = Path(dirpath) / filename
                if file_path.suffix.lower() not in THEME_ICON_EXTENSIONS:
                    continue
                try:
                    if file_path.is_symlink() and not file_path.resolve().is_relative_to(root_resolved):
                        continue
                    if not file_path.is_file():
                        continue
                    stat_result = file_path.stat()
                except OSError:
                    continue
                if stat_result.st_size <= 0 or stat_result.st_size > max_icon_bytes:
                    continue
                try:
                    rel_path = file_path.relative_to(theme_dir).as_posix()
                except ValueError:
                    continue
                if not rel_path or rel_path == ".." or "/../" in rel_path or rel_path.startswith("../"):
                    continue
                candidates[rel_path] = file_path
            if len(candidates) >= max_files:
                break

    if icon_name:
        if os.path.isabs(icon_name):
            try:
                absolute_path = Path(icon_name)
                if (
                    absolute_path.suffix.lower() in THEME_ICON_EXTENSIONS
                    and absolute_path.is_file()
                    and 0 < absolute_path.stat().st_size <= max_icon_bytes
                    and len(candidates) < max_files
                ):
                    candidates.setdefault(absolute_path.name, absolute_path)
            except OSError:
                pass
        elif not candidates and Path(icon_name).name == icon_name and icon_name not in ("", ".", ".."):
            for directory in ICON_SEARCH_DIRS:
                expanded = Path(os.path.expanduser(directory))
                found: Path | None = None
                for extension in (".png", ".svg", ".xpm"):
                    candidate = expanded / f"{icon_name}{extension}"
                    try:
                        if candidate.is_file() and candidate.stat().st_size <= max_icon_bytes:
                            found = candidate
                            break
                    except OSError:
                        continue
                if found is not None:
                    if len(candidates) < max_files:
                        candidates.setdefault(found.name, found)
                    break

    return candidates


def scan_theme_snapshot(
    icon_theme_path: str,
    icon_name: str,
    *,
    max_files: int = TRAY_MAX_THEME_FILES,
    max_icon_bytes: int = TRAY_MAX_ICON_BYTES,
) -> tuple[dict[str, Path], str]:
    """Returns candidate theme files and a deterministic SHA-256 theme digest."""
    files = _collect_theme_candidates(
        icon_theme_path,
        icon_name,
        max_files=max_files,
        max_icon_bytes=max_icon_bytes,
    )
    entries: list[list[Any]] = []
    for rel_path in sorted(files):
        try:
            stat_result = files[rel_path].stat()
        except OSError:
            continue
        entries.append([rel_path, int(stat_result.st_mtime_ns), int(stat_result.st_size)])
    payload = json.dumps([icon_theme_path, entries], separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return files, digest


class ThemeSnapshotCache:
    """PERF-4 deduplicating theme-file snapshotter keyed by tray item key."""

    def __init__(
        self,
        *,
        max_theme_files: int = TRAY_MAX_THEME_FILES,
        max_icon_bytes: int = TRAY_MAX_ICON_BYTES,
    ) -> None:
        self.max_theme_files = max_theme_files
        self.max_icon_bytes = max_icon_bytes
        self.last_sent_theme_digest: dict[str, str] = {}

    def clear(self, key: str) -> None:
        self.last_sent_theme_digest.pop(key, None)

    def snapshot(
        self,
        key: str,
        icon_theme_path: str,
        icon_name: str,
        *,
        force: bool = False,
    ) -> dict[str, str] | None:
        files, digest = scan_theme_snapshot(
            icon_theme_path,
            icon_name,
            max_files=self.max_theme_files,
            max_icon_bytes=self.max_icon_bytes,
        )
        if not force and self.last_sent_theme_digest.get(key) == digest:
            return None
        encoded: dict[str, str] = {}
        for rel_path, file_path in files.items():
            try:
                raw = file_path.read_bytes()
            except OSError:
                continue
            if len(raw) > self.max_icon_bytes:
                continue
            encoded[rel_path] = base64.b64encode(raw).decode("ascii")
        self.last_sent_theme_digest[key] = digest
        return encoded


# ------------------------------------------------------------------------------
# Small pure helpers (filtering, menu labels, service references, lifecycle)
# ------------------------------------------------------------------------------


def is_ignored_tray_id(item_id: str, title: str = "") -> bool:
    return bool(
        (item_id and item_id.strip().lower() in IGNORED_TRAY_IDS)
        or (title and title.strip().lower() in IGNORED_TRAY_IDS)
    )


def is_ignored_process_name(name: str) -> bool:
    cleaned = name.strip().lower()
    if not cleaned:
        return False
    if cleaned in IGNORED_GUEST_PROCS:
        return True
    if len(cleaned) >= 15:
        return any(proc.startswith(cleaned) for proc in IGNORED_GUEST_PROCS)
    return False


def proc_exe_basename(link_target: str) -> str:
    """Normalizes a /proc/<pid>/exe readlink target (stripping ' (deleted)')."""
    return os.path.basename(link_target.removesuffix(" (deleted)")).strip().lower()


def is_quit_label(label: str) -> bool:
    if not label:
        return False
    text = label.split("\t", 1)[0]
    normalized = re.sub(r"_+", "", text).strip().lower()
    normalized = normalized.rstrip(".… ").strip()
    if not normalized:
        return False
    if normalized in QUIT_LABEL_KEYWORDS:
        return True
    tokens = normalized.split()
    return bool(tokens) and tokens[0] in QUIT_LABEL_KEYWORDS


def parse_sni_service_ref(service: str, sender: str = "") -> tuple[str, str]:
    if not service:
        return ("", "")
    if service.startswith("/"):
        return (sender, service)
    if "/" in service:
        bus_name, rest = service.split("/", 1)
        return (bus_name, "/" + rest)
    return (service, "/StatusNotifierItem")


def split_item_service_and_path(item_str: str) -> tuple[str, str]:
    if "/" in item_str:
        bus_name, rest = item_str.split("/", 1)
        return (bus_name, "/" + rest)
    return (item_str, "/StatusNotifierItem")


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


def should_monitor_stdin(stdin_mode: int) -> bool:
    """BUG-9: only pipe/socket stdin (hybrid SSH) is a lifecycle channel; /dev/null is not."""
    return stat.S_ISFIFO(stdin_mode) or stat.S_ISSOCK(stdin_mode)


def decode_host_command_line(line: bytes | str) -> protocol.TrayHostCommand | None:
    if isinstance(line, bytes):
        stripped: bytes | str = line.strip()
    else:
        stripped = line.strip()
    if not stripped:
        return None
    try:
        return cast(
            protocol.TrayHostCommand,
            protocol.decode_jsonl(stripped, protocol.TrayHostCommand),
        )
    except ProtocolError:
        return None


# ------------------------------------------------------------------------------
# Exported D-Bus service interfaces
# ------------------------------------------------------------------------------


class StatusNotifierWatcherInterface(ServiceInterface):
    """Embedded org.kde.StatusNotifierWatcher for headless guest sessions."""

    def __init__(self, agent: "GuestTrayAgent", interface_name: str = SNW_IFACE) -> None:
        super().__init__(interface_name)
        self.agent = agent

    @method()
    def RegisterStatusNotifierItem(self, service: DBusStr) -> None:
        service_text = str(service)
        sender = self.agent.take_pending_registration_sender(service_text)
        self.agent.schedule_item_registration(service_text, sender)

    @method()
    def RegisterStatusNotifierHost(self, service: DBusStr) -> None:
        self.agent.emit_watcher_host_registered()

    @dbus_property(access=PropertyAccess.READ)
    def RegisteredStatusNotifierItems(self) -> DBusStrList:
        return list(self.agent.registered_items.keys())

    @dbus_property(access=PropertyAccess.READ)
    def IsStatusNotifierHostRegistered(self) -> DBusBool:
        return True

    @dbus_property(access=PropertyAccess.READ)
    def ProtocolVersion(self) -> DBusInt32:
        return 0

    @dbus_signal()
    def StatusNotifierItemRegistered(self, service: str) -> DBusStr:
        return service

    @dbus_signal()
    def StatusNotifierItemUnregistered(self, service: str) -> DBusStr:
        return service

    @dbus_signal()
    def StatusNotifierHostRegistered(self) -> None:
        return None

    @dbus_signal()
    def StatusNotifierHostUnregistered(self) -> None:
        return None


class NotificationsInterface(ServiceInterface):
    """org.freedesktop.Notifications bridge returning IDs immediately (BUG-9)."""

    def __init__(self, emit: Callable[[protocol.TrayGuestEvent], None]) -> None:
        super().__init__(NOTIF_IFACE)
        self._emit = emit
        self._next_notif_id = 0

    @method()
    def GetCapabilities(self) -> DBusStrList:
        return ["body", "body-markup"]

    @method()
    def GetServerInformation(self) -> DBusServerInfo:
        return ("wayport", "wayport", __version__, "1.2")

    @method()
    def Notify(
        self,
        app_name: DBusStr,
        replaces_id: DBusUInt32,
        app_icon: DBusStr,
        summary: DBusStr,
        body: DBusStr,
        actions: DBusStrList,
        hints: DBusDict,
        expire_timeout: DBusInt32,
    ) -> DBusUInt32:
        return self.notify_impl(
            app_name,
            replaces_id,
            app_icon,
            summary,
            body,
            expire_timeout,
        )

    @method()
    def CloseNotification(self, id: DBusUInt32) -> None:
        self.NotificationClosed(int(id) & 0xFFFFFFFF, 3)

    @dbus_signal()
    def NotificationClosed(self, nid: int, reason: int) -> DBusTwoUInt32:
        return (nid, reason)

    @dbus_signal()
    def ActionInvoked(self, nid: int, action_key: str) -> DBusUInt32Str:
        return (nid, action_key)

    def notify_impl(
        self,
        app_name: str,
        replaces_id: int,
        app_icon: str,
        summary: str,
        body: str,
        expire_timeout: int = -1,
    ) -> int:
        replaced = int(replaces_id or 0) & 0xFFFFFFFF
        if replaced > 0:
            notif_id = replaced
        else:
            self._next_notif_id = (self._next_notif_id % 0xFFFFFFFF) + 1
            notif_id = self._next_notif_id
        event = protocol.NotificationWireEvent(
            id=notif_id,
            replaces_id=replaced,
            app_name=str(app_name or ""),
            app_icon=str(app_icon or ""),
            summary=str(summary or ""),
            body=str(body or ""),
            timeout=int(expire_timeout),
        )
        self._emit(event)
        return notif_id


class ScreenSaverInterface(ServiceInterface):
    """Fast org.freedesktop.ScreenSaver stub so apps never stall on guest sleep."""

    def __init__(self, counter: list[int] | None = None) -> None:
        super().__init__(SCREENSAVER_IFACE)
        self._counter = counter if counter is not None else [1000]

    @method()
    def Inhibit(self, application_name: DBusStr, reason_for_inhibit: DBusStr) -> DBusUInt32:
        self._counter[0] = (self._counter[0] % 0xFFFFFFFF) + 1
        return self._counter[0]

    @method()
    def UnInhibit(self, cookie: DBusUInt32) -> None:
        return None

    @method()
    def GetActive(self) -> DBusBool:
        return False


# ------------------------------------------------------------------------------
# Guest tray agent core
# ------------------------------------------------------------------------------


@dataclass
class GuestProcInfo:
    allowed: bool
    proc_info: str
    pid: int
    instance_id: str = ""


@dataclass
class TrayItem:
    key: str
    bus_name: str
    owner: str
    obj_path: str
    sni_interface: str
    menu_path: str
    pid: int
    instance_id: str
    match_rules: list[str] = field(default_factory=list)
    menu_layout: protocol.MenuLayoutWire | None = None


class GuestTrayAgent:
    """Async guest-side SNI watcher/notifications bridge talking pure JSONL."""

    def __init__(
        self,
        bus: Any,
        emit: Callable[[protocol.TrayGuestEvent], None],
        *,
        debug: bool = False,
        call_timeout: float = DBUS_CALL_TIMEOUT_SEC,
        scan_interval: float = TRAY_SCAN_INTERVAL_SEC,
    ) -> None:
        self.bus = bus
        self.emit_event = emit
        self.debug = debug
        self.call_timeout = call_timeout
        self.scan_interval = scan_interval

        self.items: dict[str, TrayItem] = {}
        self.registered_items: dict[str, str] = {}
        self.theme_cache = ThemeSnapshotCache()
        self.last_sent_theme_digest = self.theme_cache.last_sent_theme_digest
        self.last_quit_click_ts: dict[str, float] = {}

        self.watcher_iface: StatusNotifierWatcherInterface | None = None
        self.watcher_iface_fdo: StatusNotifierWatcherInterface | None = None
        self.notifications_iface: NotificationsInterface | None = None
        self.screensaver_ifaces: list[ScreenSaverInterface] = []

        self._owns_watcher = False
        self._owns_notifications = False
        self._owns_screensaver = False
        self._pending_registrations: list[tuple[str, str]] = []
        self._registering: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._scan_task: asyncio.Task[None] | None = None
        self._message_handler: Callable[[Message], Any] | None = None
        self._started = False
        self._stopped = False
        self._host_name = f"org.kde.StatusNotifierHost-{os.getpid()}"

    # -- logging / task helpers ------------------------------------------------

    def log(self, message: str, *, force: bool = False) -> None:
        if force or self.debug:
            _log_stderr(message)

    def spawn_task(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def drain_tasks(self) -> None:
        while self._tasks:
            tasks = list(self._tasks)
            await asyncio.gather(*tasks, return_exceptions=True)
            for task in tasks:
                self._tasks.discard(task)

    def _unique_name(self) -> str:
        return str(getattr(self.bus, "unique_name", None) or "")

    # -- lifecycle -------------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        add_handler = getattr(self.bus, "add_message_handler", None)
        if callable(add_handler):
            self._message_handler = self._on_bus_message
            add_handler(self._message_handler)
        await self._add_match_rule(NAME_OWNER_CHANGED_RULE)
        for rule in WATCHER_SIGNAL_RULES:
            await self._add_match_rule(rule)

        self.watcher_iface = StatusNotifierWatcherInterface(self, SNW_IFACE)
        self.watcher_iface_fdo = StatusNotifierWatcherInterface(self, SNW_IFACE_FDO)
        self.notifications_iface = NotificationsInterface(self.emit_event)
        screensaver_counter = [1000]
        self.screensaver_ifaces = [
            ScreenSaverInterface(screensaver_counter),
            ScreenSaverInterface(screensaver_counter),
        ]
        self.bus.export(SNW_OBJ_PATH, self.watcher_iface)
        self.bus.export(SNW_OBJ_PATH, self.watcher_iface_fdo)
        self.bus.export(NOTIF_OBJ_PATH, self.notifications_iface)
        for path, iface in zip(SCREENSAVER_PATHS, self.screensaver_ifaces, strict=True):
            self.bus.export(path, iface)

        await self._claim_services()
        try:
            await self.scan_watcher_items()
        except Exception as exc:
            self.log(f"Initial watcher scan failed: {exc}", force=True)
        self._scan_task = asyncio.get_running_loop().create_task(self._scan_loop())

    async def shutdown(self) -> None:
        self._stopped = True
        if self._scan_task is not None:
            self._scan_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scan_task
            self._scan_task = None
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if self._message_handler is not None:
            remove_handler = getattr(self.bus, "remove_message_handler", None)
            if callable(remove_handler):
                with contextlib.suppress(Exception):
                    remove_handler(self._message_handler)
            self._message_handler = None
        unexport = getattr(self.bus, "unexport", None)
        if callable(unexport):
            for path in (SNW_OBJ_PATH, NOTIF_OBJ_PATH, *SCREENSAVER_PATHS):
                with contextlib.suppress(Exception):
                    unexport(path)

    async def _scan_loop(self) -> None:
        try:
            while not self._stopped:
                await asyncio.sleep(self.scan_interval)
                if self._stopped:
                    break
                try:
                    await self.scan_watcher_items()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.log(f"Watcher scan failed: {exc}")
        except asyncio.CancelledError:
            return

    # -- PERF-4 timed D-Bus calls ----------------------------------------------

    async def _call_remote(self, message: Message) -> Message | None:
        try:
            reply = await asyncio.wait_for(self.bus.call(message), timeout=self.call_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self.log(f"D-Bus call timed out after {self.call_timeout}s: {message.member}")
            return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log(f"D-Bus call failed ({message.member}): {exc}")
            return None
        if getattr(reply, "message_type", None) == MessageType.ERROR:
            self.log(
                f"D-Bus error for {message.member}: {getattr(reply, 'error_name', '')}"
            )
        return cast(Message, reply)

    async def _send_remote(self, message: Message) -> None:
        try:
            message.flags = MessageFlag.NO_REPLY_EXPECTED
            result = self.bus.send(message)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                await asyncio.wait_for(result, timeout=self.call_timeout)
        except (asyncio.TimeoutError, TimeoutError):
            self.log(f"D-Bus send timed out: {message.member}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log(f"D-Bus send failed ({message.member}): {exc}")

    async def _add_match_rule(self, rule: str) -> None:
        self.log(f"AddMatch: {rule}")
        await self._call_remote(
            Message(
                destination=DBUS_SERVICE_NAME,
                path=DBUS_SERVICE_PATH,
                interface=DBUS_SERVICE_IFACE,
                member="AddMatch",
                signature="s",
                body=[rule],
            )
        )

    async def _remove_match_rule(self, rule: str) -> None:
        await self._call_remote(
            Message(
                destination=DBUS_SERVICE_NAME,
                path=DBUS_SERVICE_PATH,
                interface=DBUS_SERVICE_IFACE,
                member="RemoveMatch",
                signature="s",
                body=[rule],
            )
        )

    # -- service claiming ------------------------------------------------------

    async def _claim_services(self) -> None:
        watcher_flags = NameFlag.ALLOW_REPLACEMENT | NameFlag.DO_NOT_QUEUE
        try:
            kde_reply = await self.bus.request_name(SNW_BUS_NAME, flags=watcher_flags)
            fdo_reply = await self.bus.request_name(SNW_BUS_NAME_FDO, flags=watcher_flags)
            self._owns_watcher = any(
                reply in (RequestNameReply.PRIMARY_OWNER, RequestNameReply.ALREADY_OWNER)
                for reply in (kde_reply, fdo_reply)
            )
        except Exception as exc:
            self.log(f"Could not claim StatusNotifierWatcher: {exc}", force=True)
        if self._owns_watcher:
            self.log("Headless VM mode: activated built-in StatusNotifierWatcher", force=True)
        else:
            await self._register_host_with_external_watcher()

        try:
            notif_reply = await self.bus.request_name(
                NOTIF_BUS_NAME,
                flags=NameFlag.ALLOW_REPLACEMENT | NameFlag.REPLACE_EXISTING | NameFlag.DO_NOT_QUEUE,
            )
            self._owns_notifications = notif_reply in (
                RequestNameReply.PRIMARY_OWNER,
                RequestNameReply.ALREADY_OWNER,
            )
            if self._owns_notifications:
                self.log("Activated built-in org.freedesktop.Notifications bridge", force=True)
        except Exception as exc:
            self.log(f"Could not claim org.freedesktop.Notifications: {exc}", force=True)

        try:
            screensaver_reply = await self.bus.request_name(
                SCREENSAVER_BUS_NAME,
                flags=NameFlag.ALLOW_REPLACEMENT | NameFlag.DO_NOT_QUEUE,
            )
            self._owns_screensaver = screensaver_reply in (
                RequestNameReply.PRIMARY_OWNER,
                RequestNameReply.ALREADY_OWNER,
            )
        except Exception:
            self._owns_screensaver = False

        with contextlib.suppress(Exception):
            await self.bus.request_name(
                self._host_name,
                flags=NameFlag.ALLOW_REPLACEMENT | NameFlag.DO_NOT_QUEUE,
            )

    async def _register_host_with_external_watcher(self) -> None:
        for destination in (SNW_BUS_NAME, SNW_BUS_NAME_FDO):
            reply = await self._call_remote(
                Message(
                    destination=destination,
                    path=SNW_OBJ_PATH,
                    interface=SNW_IFACE,
                    member="RegisterStatusNotifierHost",
                    signature="s",
                    body=[self._host_name],
                )
            )
            if reply is not None and reply.message_type == MessageType.METHOD_RETURN:
                return

    # -- watcher signals / item registry --------------------------------------

    def emit_watcher_item_registered(self, item_str: str) -> None:
        for iface in (self.watcher_iface, self.watcher_iface_fdo):
            if iface is not None:
                iface.StatusNotifierItemRegistered(item_str)

    def emit_watcher_item_unregistered(self, item_str: str) -> None:
        for iface in (self.watcher_iface, self.watcher_iface_fdo):
            if iface is not None:
                iface.StatusNotifierItemUnregistered(item_str)

    def emit_watcher_host_registered(self) -> None:
        for iface in (self.watcher_iface, self.watcher_iface_fdo):
            if iface is not None:
                iface.StatusNotifierHostRegistered()

    def take_pending_registration_sender(self, service: str) -> str:
        for index, (pending_service, sender) in enumerate(self._pending_registrations):
            if pending_service == service:
                del self._pending_registrations[index]
                return sender
        return ""

    def schedule_item_registration(self, service: str, sender: str) -> None:
        bus_name, obj_path = parse_sni_service_ref(service, sender)
        if not bus_name:
            return
        self.spawn_task(self._register_requested_item(bus_name, obj_path))

    async def _register_requested_item(self, bus_name: str, obj_path: str) -> None:
        owner = await self.resolve_unique_owner(bus_name)
        key = f"{owner}{obj_path}"
        if self._owns_watcher and key not in self.registered_items:
            self.registered_items[key] = owner
            self.emit_watcher_item_registered(key)
        await self.try_register_item(key, bus_name, owner, obj_path)

    async def resolve_unique_owner(self, bus_name: str) -> str:
        if not bus_name:
            return bus_name
        if bus_name.startswith(":"):
            return bus_name
        reply = await self._call_remote(
            Message(
                destination=DBUS_SERVICE_NAME,
                path=DBUS_SERVICE_PATH,
                interface=DBUS_SERVICE_IFACE,
                member="GetNameOwner",
                signature="s",
                body=[bus_name],
            )
        )
        if reply is not None and reply.message_type == MessageType.METHOD_RETURN and reply.body:
            return str(reply.body[0])
        return bus_name

    async def _query_external_watcher_items(self) -> list[str] | None:
        for destination in (SNW_BUS_NAME, SNW_BUS_NAME_FDO):
            reply = await self._call_remote(
                Message(
                    destination=destination,
                    path=SNW_OBJ_PATH,
                    interface=PROPS_IFACE,
                    member="Get",
                    signature="ss",
                    body=[SNW_IFACE, "RegisteredStatusNotifierItems"],
                )
            )
            if reply is None or reply.message_type != MessageType.METHOD_RETURN or not reply.body:
                continue
            value = reply.body[0]
            if isinstance(value, Variant):
                value = value.value
            if isinstance(value, (list, tuple)):
                return [str(entry) for entry in value]
        return None

    async def scan_watcher_items(self) -> None:
        if self._owns_watcher:
            registered: list[str] | None = list(self.registered_items.keys())
        else:
            registered = await self._query_external_watcher_items()
        if registered is None:
            return
        current_keys: set[str] = set()
        for item_str in registered:
            bus_name, obj_path = split_item_service_and_path(str(item_str))
            owner = await self.resolve_unique_owner(bus_name)
            key = f"{owner}{obj_path}"
            current_keys.add(key)
            if key not in self.items and key not in self._registering:
                self.spawn_task(self.try_register_item(key, bus_name, owner, obj_path))
        for old_key in list(self.items.keys()):
            if old_key not in current_keys:
                await self.unregister_item(old_key)

    # -- bus message dispatch (signals + sender capture) -----------------------

    def _on_bus_message(self, message: Message) -> None:
        message_type = message.message_type
        if message_type == MessageType.METHOD_CALL:
            if message.member == "RegisterStatusNotifierItem" and message.path == SNW_OBJ_PATH:
                service = str(message.body[0]) if message.body else ""
                self._pending_registrations.append((service, message.sender or ""))
            return
        if message_type != MessageType.SIGNAL:
            return
        interface = message.interface or ""
        member = message.member or ""
        sender = message.sender or ""
        path = message.path or ""
        body = message.body or []

        if interface == DBUS_SERVICE_IFACE and member == "NameOwnerChanged":
            if len(body) >= 3:
                self._handle_name_owner_changed(str(body[0]), str(body[1]), str(body[2]))
            return
        if interface in (SNW_IFACE, SNW_IFACE_FDO):
            if self._owns_watcher or sender == self._unique_name():
                return
            if member == "StatusNotifierItemRegistered" and body:
                self.spawn_task(self._handle_external_registered(str(body[0])))
            elif member == "StatusNotifierItemUnregistered" and body:
                self.spawn_task(self._handle_external_unregistered(str(body[0])))
            return
        if interface in (SNI_IFACE, SNI_IFACE_FDO) and member in SNI_UPDATE_SIGNALS:
            key = self._find_item_key(sender, path)
            if key is not None:
                self.spawn_task(self.push_sni_update(key))
            return
        if interface == DBUSMENU_IFACE and member in MENU_UPDATE_SIGNALS:
            for key, meta in list(self.items.items()):
                if meta.owner == sender and meta.menu_path == path:
                    self.spawn_task(self.push_menu_update(key))
                    break

    def _find_item_key(self, sender: str, path: str) -> str | None:
        for key, meta in self.items.items():
            if meta.owner == sender and meta.obj_path == path:
                return key
        return None

    def _handle_name_owner_changed(self, name: str, old_owner: str, new_owner: str) -> None:
        own_unique = self._unique_name()
        if name in (SNW_BUS_NAME, SNW_BUS_NAME_FDO):
            if not new_owner:
                self._owns_watcher = False
                self.spawn_task(self._claim_services())
            elif new_owner != own_unique:
                self._owns_watcher = False
                self.spawn_task(self._register_host_with_external_watcher())
            return
        if name == NOTIF_BUS_NAME:
            if not new_owner:
                self._owns_notifications = False
                self.spawn_task(self._claim_services())
            elif new_owner != own_unique:
                self._owns_notifications = False
            return
        if name == SCREENSAVER_BUS_NAME:
            if not new_owner:
                self._owns_screensaver = False
                self.spawn_task(self._claim_services())
            elif new_owner != own_unique:
                self._owns_screensaver = False
            return
        if old_owner and not new_owner:
            for item_str, owner in list(self.registered_items.items()):
                if owner == old_owner:
                    self.registered_items.pop(item_str, None)
                    self.emit_watcher_item_unregistered(item_str)
            for key, meta in list(self.items.items()):
                if meta.owner == old_owner or meta.bus_name == name:
                    self.spawn_task(self.unregister_item(key))

    async def _handle_external_registered(self, item_str: str) -> None:
        bus_name, obj_path = split_item_service_and_path(item_str)
        owner = await self.resolve_unique_owner(bus_name)
        await self.try_register_item(f"{owner}{obj_path}", bus_name, owner, obj_path)

    async def _handle_external_unregistered(self, item_str: str) -> None:
        bus_name, obj_path = split_item_service_and_path(item_str)
        owner = await self.resolve_unique_owner(bus_name)
        await self.unregister_item(f"{owner}{obj_path}")

    # -- SNI state fetching ----------------------------------------------------

    async def _get_all_props(
        self,
        owner: str,
        obj_path: str,
        interfaces: tuple[str, ...],
    ) -> tuple[dict[str, Any], str] | None:
        for interface_name in interfaces:
            reply = await self._call_remote(
                Message(
                    destination=owner,
                    path=obj_path,
                    interface=PROPS_IFACE,
                    member="GetAll",
                    signature="s",
                    body=[interface_name],
                )
            )
            if reply is None:
                return None
            if (
                reply.message_type == MessageType.METHOD_RETURN
                and reply.body
                and isinstance(reply.body[0], Mapping)
            ):
                return dict(reply.body[0]), interface_name
        return None

    def build_state_for_props(
        self,
        key: str,
        raw_props: Mapping[str, Any],
        *,
        force_theme: bool = False,
    ) -> protocol.TrayItemStateWire:
        icon_theme_path = _prop_str(raw_props, "IconThemePath")
        icon_name = _prop_str(raw_props, "IconName")
        theme_files = self.theme_cache.snapshot(
            key,
            icon_theme_path,
            icon_name,
            force=force_theme,
        )
        return build_sni_state(raw_props, theme_files=theme_files)

    async def fetch_sni_state(
        self,
        key: str,
        owner: str,
        obj_path: str,
        *,
        sni_interface: str = SNI_IFACE,
        force_theme: bool = False,
    ) -> tuple[protocol.TrayItemStateWire, str] | None:
        interfaces = (
            (sni_interface, SNI_IFACE_FDO)
            if sni_interface != SNI_IFACE_FDO
            else (SNI_IFACE_FDO,)
        )
        result = await self._get_all_props(owner, obj_path, interfaces)
        if result is None:
            return None
        raw_props, actual_interface = result
        state = self.build_state_for_props(key, raw_props, force_theme=force_theme)
        return state, actual_interface

    async def fetch_menu_layout(
        self,
        owner: str,
        menu_path: str,
    ) -> protocol.MenuLayoutWire | None:
        if not owner or not menu_path:
            return None
        reply = await self._call_remote(
            Message(
                destination=owner,
                path=menu_path,
                interface=DBUSMENU_IFACE,
                member="GetLayout",
                signature="iias",
                body=[0, -1, []],
            )
        )
        if reply is None or reply.message_type != MessageType.METHOD_RETURN:
            return None
        if not reply.body or len(reply.body) < 2:
            return None
        try:
            revision = int(reply.body[0])
            root = serialize_menu_node(reply.body[1])
        except (TypeError, ValueError, IndexError):
            return None
        return protocol.MenuLayoutWire(revision=revision, root=root)

    # -- process inspection / filtering ---------------------------------------

    async def inspect_guest_process(
        self,
        owner: str,
        item_id: str,
        title: str = "",
    ) -> GuestProcInfo:
        if is_ignored_tray_id(item_id, title):
            return GuestProcInfo(False, f"ignored_id:{item_id}", 0, "")
        reply = await self._call_remote(
            Message(
                destination=DBUS_SERVICE_NAME,
                path=DBUS_SERVICE_PATH,
                interface=DBUS_SERVICE_IFACE,
                member="GetConnectionUnixProcessID",
                signature="s",
                body=[owner],
            )
        )
        if (
            reply is None
            or reply.message_type != MessageType.METHOD_RETURN
            or not reply.body
        ):
            return GuestProcInfo(True, "unknown_proc", 0, "")
        try:
            pid = int(reply.body[0])
        except (TypeError, ValueError):
            return GuestProcInfo(True, "unknown_proc", 0, "")

        comm = ""
        exe_name = ""
        cmdline_exe = ""
        instance_id = ""
        with contextlib.suppress(OSError):
            comm = (
                Path(f"/proc/{pid}/comm")
                .read_text(encoding="utf-8", errors="ignore")
                .strip()
                .lower()
            )
        with contextlib.suppress(OSError):
            exe_name = proc_exe_basename(os.readlink(f"/proc/{pid}/exe"))
        with contextlib.suppress(OSError):
            raw_cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
            parts = [part for part in raw_cmdline.split(b"\x00") if part]
            if parts:
                cmdline_exe = (
                    os.path.basename(parts[0].decode("utf-8", errors="ignore"))
                    .strip()
                    .lower()
                )
        with contextlib.suppress(OSError):
            for entry in Path(f"/proc/{pid}/environ").read_bytes().split(b"\x00"):
                if entry.startswith(b"WAYPORT_INSTANCE_ID="):
                    instance_id = entry.split(b"=", 1)[1].decode("utf-8", errors="ignore")
                    break

        if (
            is_ignored_process_name(comm)
            or is_ignored_process_name(exe_name)
            or is_ignored_process_name(cmdline_exe)
        ):
            return GuestProcInfo(
                False,
                f"system_proc:{exe_name or cmdline_exe or comm}({pid})",
                pid,
                instance_id,
            )
        return GuestProcInfo(True, f"{exe_name or cmdline_exe or comm}({pid})", pid, instance_id)

    # -- item registration / updates -------------------------------------------

    async def try_register_item(
        self,
        key: str,
        bus_name: str,
        owner: str,
        obj_path: str,
    ) -> None:
        if key in self.items or key in self._registering:
            return
        self._registering.add(key)
        try:
            fetched = await self.fetch_sni_state(
                key,
                owner,
                obj_path,
                sni_interface=SNI_IFACE,
                force_theme=True,
            )
            if fetched is None:
                self.theme_cache.clear(key)
                return
            state, sni_interface = fetched
            proc = await self.inspect_guest_process(owner, state.Id, state.Title)
            if not proc.allowed:
                self.theme_cache.clear(key)
                self.log(f"Skipping guest tray item {state.Id!r}: {proc.proc_info}", force=True)
                return

            menu_path = state.MenuPath
            menu_layout = (
                await self.fetch_menu_layout(owner, menu_path) if menu_path else None
            )
            match_rules = await self._add_item_match_rules(owner, obj_path, sni_interface, menu_path)
            self.items[key] = TrayItem(
                key=key,
                bus_name=bus_name,
                owner=owner,
                obj_path=obj_path,
                sni_interface=sni_interface,
                menu_path=menu_path,
                pid=proc.pid,
                instance_id=proc.instance_id,
                match_rules=match_rules,
                menu_layout=menu_layout,
            )
            self.log(
                f"Bridging guest tray item '{state.Title or state.Id}' from {proc.proc_info} [{key}]",
                force=True,
            )
            self.emit_event(
                protocol.TrayItemAddedEvent(key=key, state=state, menu=menu_layout)
            )
        finally:
            self._registering.discard(key)

    async def _add_item_match_rules(
        self,
        owner: str,
        obj_path: str,
        sni_interface: str,
        menu_path: str,
    ) -> list[str]:
        rules = [
            f"type='signal',sender='{owner}',path='{obj_path}',interface='{SNI_IFACE}'",
        ]
        if sni_interface != SNI_IFACE:
            rules.append(
                f"type='signal',sender='{owner}',path='{obj_path}',"
                f"interface='{sni_interface}'"
            )
        else:
            rules.append(
                f"type='signal',sender='{owner}',path='{obj_path}',"
                f"interface='{SNI_IFACE_FDO}'"
            )
        if menu_path:
            rules.append(
                f"type='signal',sender='{owner}',path='{menu_path}',"
                f"interface='{DBUSMENU_IFACE}'"
            )
        added: list[str] = []
        for rule in rules:
            await self._add_match_rule(rule)
            added.append(rule)
        return added

    async def unregister_item(self, key: str) -> None:
        meta = self.items.pop(key, None)
        self.theme_cache.clear(key)
        last_quit_click = self.last_quit_click_ts.pop(key, 0.0)
        if meta is None:
            return
        for rule in meta.match_rules:
            await self._remove_match_rule(rule)
        self.emit_event(protocol.TrayItemRemovedEvent(key=key))
        if (
            last_quit_click > 0
            and (time.monotonic() - last_quit_click) <= TRAY_QUIT_WINDOW_SEC
            and (meta.pid > 1 or meta.instance_id)
        ):
            self.spawn_task(self._quit_watchdog(meta.pid, meta.instance_id))

    async def push_sni_update(self, key: str) -> None:
        meta = self.items.get(key)
        if meta is None:
            return
        fetched = await self.fetch_sni_state(
            key,
            meta.owner,
            meta.obj_path,
            sni_interface=meta.sni_interface,
            force_theme=False,
        )
        if fetched is None:
            return
        state, _ = fetched
        self.emit_event(protocol.TrayItemUpdatedEvent(key=key, state=state))

    async def push_menu_update(self, key: str) -> None:
        meta = self.items.get(key)
        if meta is None or not meta.menu_path:
            return
        layout = await self.fetch_menu_layout(meta.owner, meta.menu_path)
        if layout is None:
            return
        meta.menu_layout = layout
        self.emit_event(protocol.TrayMenuUpdatedEvent(key=key, menu=layout))

    # -- host command dispatch -------------------------------------------------

    async def handle_host_command(self, command: protocol.TrayHostCommand) -> None:
        try:
            if isinstance(command, protocol.ActivateCmd):
                await self._send_sni_void(
                    command.key, "Activate", "ii", [int(command.x), int(command.y)]
                )
            elif isinstance(command, protocol.SecondaryActivateCmd):
                await self._send_sni_void(
                    command.key,
                    "SecondaryActivate",
                    "ii",
                    [int(command.x), int(command.y)],
                )
            elif isinstance(command, protocol.ContextMenuCmd):
                await self._send_sni_void(
                    command.key, "ContextMenu", "ii", [int(command.x), int(command.y)]
                )
            elif isinstance(command, protocol.ScrollCmd):
                await self._send_sni_void(
                    command.key,
                    "Scroll",
                    "is",
                    [int(command.delta), str(command.orientation)],
                )
            elif isinstance(command, protocol.ProvideTokenCmd):
                await self._send_sni_void(
                    command.key,
                    "ProvideXdgActivationToken",
                    "s",
                    [str(command.token)],
                )
            elif isinstance(command, protocol.AboutToShowCmd):
                await self._handle_about_to_show(command)
            elif isinstance(command, protocol.MenuEventCmd):
                await self._handle_menu_event(command)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.log(f"Command '{type(command).__name__}' failed: {exc}")

    async def _send_sni_void(self, key: str, member: str, signature: str, body: list[Any]) -> None:
        meta = self.items.get(key)
        if meta is None:
            return
        await self._send_remote(
            Message(
                destination=meta.owner,
                path=meta.obj_path,
                interface=meta.sni_interface,
                member=member,
                signature=signature,
                body=body,
            )
        )

    async def _handle_about_to_show(self, command: protocol.AboutToShowCmd) -> None:
        meta = self.items.get(command.key)
        if meta is None or not meta.menu_path:
            return
        reply = await self._call_remote(
            Message(
                destination=meta.owner,
                path=meta.menu_path,
                interface=DBUSMENU_IFACE,
                member="AboutToShow",
                signature="i",
                body=[int(command.menu_id)],
            )
        )
        need_update = False
        if (
            reply is not None
            and reply.message_type == MessageType.METHOD_RETURN
            and reply.body
        ):
            need_update = bool(reply.body[0])
        if need_update:
            await self.push_menu_update(command.key)

    async def _handle_menu_event(self, command: protocol.MenuEventCmd) -> None:
        meta = self.items.get(command.key)
        if meta is None or not meta.menu_path:
            return
        event_id = str(command.event_id)
        if event_id not in MENU_EVENT_IDS:
            return
        if event_id == "clicked":
            label = self._find_menu_label(meta, int(command.menu_id))
            if is_quit_label(label):
                self.last_quit_click_ts[command.key] = time.monotonic()
        await self._call_remote(
            Message(
                destination=meta.owner,
                path=meta.menu_path,
                interface=DBUSMENU_IFACE,
                member="Event",
                signature="isvu",
                body=[
                    int(command.menu_id),
                    event_id,
                    Variant("i", 0),
                    int(command.timestamp) & 0xFFFFFFFF,
                ],
            )
        )
        if event_id == "clicked":
            await self.push_menu_update(command.key)

    def _find_menu_label(self, meta: TrayItem, menu_id: int) -> str:
        if meta.menu_layout is None:
            return ""
        node = find_menu_node(meta.menu_layout.root, menu_id)
        if node is None:
            return ""
        label = node.props.get("label")
        if label is not None and isinstance(label.v, str):
            return label.v
        return ""

    # -- quit watchdog ---------------------------------------------------------

    async def _quit_watchdog(self, pid: int, instance_id: str) -> None:
        await asyncio.sleep(TRAY_QUIT_WATCHDOG_DELAY_SEC)
        targets = self._find_lingering_pids(pid, instance_id)
        if not targets:
            return
        self.log(
            f"Watchdog: cleaning up lingering process tree after tray quit: {sorted(targets)}",
            force=True,
        )
        for target_pid in targets:
            with contextlib.suppress(OSError):
                os.kill(target_pid, signal.SIGTERM)
        await asyncio.sleep(0.3)
        for target_pid in targets:
            with contextlib.suppress(OSError):
                os.kill(target_pid, signal.SIGKILL)

    def _find_lingering_pids(self, pid: int, instance_id: str) -> set[int]:
        target_pids: set[int] = set()
        self_pid = os.getpid()
        if instance_id:
            needle = f"WAYPORT_INSTANCE_ID={instance_id}".encode()
            helper_tokens = QUIT_WATCHDOG_HELPER_TOKENS
            for proc_dir in Path("/proc").glob("[0-9]*"):
                try:
                    candidate_pid = int(proc_dir.name)
                except ValueError:
                    continue
                if candidate_pid <= 1 or candidate_pid == self_pid:
                    continue
                try:
                    cmdline = (
                        (proc_dir / "cmdline")
                        .read_bytes()
                        .replace(b"\x00", b" ")
                        .decode("utf-8", errors="ignore")
                    )
                    if any(token in cmdline for token in helper_tokens):
                        continue
                    env_items = (proc_dir / "environ").read_bytes().split(b"\x00")
                    if needle in env_items:
                        target_pids.add(candidate_pid)
                except OSError:
                    continue
        elif pid > 1:
            try:
                os.kill(pid, 0)
                target_pids.add(pid)
            except OSError:
                pass
        return target_pids


# ------------------------------------------------------------------------------
# Wire channels (stdio streams and AF_VSOCK socket)
# ------------------------------------------------------------------------------


class WireChannel(Protocol):
    async def readline(self) -> bytes: ...

    def write_line(self, data: bytes) -> None: ...

    async def close(self) -> None: ...


class StreamWireChannel:
    """WireChannel over an asyncio StreamReader + synchronous writer callback."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        write_fn: Callable[[bytes], None],
    ) -> None:
        self._reader = reader
        self._write_fn = write_fn

    async def readline(self) -> bytes:
        try:
            return await self._reader.readline()
        except (OSError, ValueError):
            return b""

    def write_line(self, data: bytes) -> None:
        self._write_fn(data)

    async def close(self) -> None:
        return None


class SocketWireChannel:
    """WireChannel over a non-blocking AF_VSOCK socket with an output queue."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._buffer = bytearray()
        self._out: asyncio.Queue[bytes] = asyncio.Queue()
        self._writer_task: asyncio.Task[None] | None = None
        self._closed = False

    async def start(self) -> None:
        self._writer_task = asyncio.get_running_loop().create_task(self._writer_loop())

    async def _writer_loop(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while True:
                data = await self._out.get()
                await loop.sock_sendall(self._sock, data)
        except (OSError, asyncio.CancelledError):
            return

    def write_line(self, data: bytes) -> None:
        if self._closed:
            return
        with contextlib.suppress(Exception):
            self._out.put_nowait(data)

    async def readline(self) -> bytes:
        loop = asyncio.get_running_loop()
        while True:
            newline = self._buffer.find(b"\n")
            if newline >= 0:
                line = bytes(self._buffer[: newline + 1])
                del self._buffer[: newline + 1]
                return line
            if len(self._buffer) > MAX_WIRE_LINE_BYTES:
                return b""
            try:
                chunk = await loop.sock_recv(self._sock, 65536)
            except OSError:
                return b""
            if not chunk:
                if self._buffer:
                    line = bytes(self._buffer)
                    self._buffer.clear()
                    return line
                return b""
            self._buffer.extend(chunk)

    async def close(self) -> None:
        self._closed = True
        if self._writer_task is not None:
            self._writer_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._writer_task
            self._writer_task = None
        with contextlib.suppress(OSError):
            self._sock.close()


async def connect_vsock_channel(
    port: int,
    host_cid: int = VMADDR_CID_HOST,
) -> SocketWireChannel:
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.setblocking(False)
    loop = asyncio.get_running_loop()
    try:
        await loop.sock_connect(sock, (host_cid, port))
    except Exception:
        with contextlib.suppress(OSError):
            sock.close()
        raise
    channel = SocketWireChannel(sock)
    await channel.start()
    return channel


async def _create_stdin_stream_reader() -> asyncio.StreamReader | None:
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, ValueError, OSError):
        return None
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return None
    reader = asyncio.StreamReader(limit=MAX_WIRE_LINE_BYTES)
    if stat.S_ISREG(mode):
        try:
            data = sys.stdin.buffer.read()
        except (OSError, ValueError):
            data = b""
        if data:
            reader.feed_data(data)
        reader.feed_eof()
        return reader
    loop = asyncio.get_running_loop()
    protocol_obj = asyncio.StreamReaderProtocol(reader)
    try:
        await loop.connect_read_pipe(lambda: protocol_obj, sys.stdin.buffer)
    except (OSError, ValueError, NotImplementedError):
        return None
    return reader


def _make_stdout_writer(stop_event: asyncio.Event) -> Callable[[bytes], None]:
    def _write(data: bytes) -> None:
        try:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
        except (BrokenPipeError, OSError, ValueError):
            stop_event.set()

    return _write


async def _reader_loop(
    channel: WireChannel,
    stop_event: asyncio.Event,
    agent: GuestTrayAgent,
) -> None:
    try:
        while not stop_event.is_set():
            line = await channel.readline()
            if not line:
                stop_event.set()
                return
            command = decode_host_command_line(line)
            if command is not None:
                agent.spawn_task(agent.handle_host_command(command))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log_stderr(f"Tray command reader stopped: {exc}")
        stop_event.set()


async def _stdin_eof_watcher(
    reader: asyncio.StreamReader,
    stop_event: asyncio.Event,
) -> None:
    try:
        while not stop_event.is_set():
            line = await reader.readline()
            if not line:
                stop_event.set()
                return
    except asyncio.CancelledError:
        raise
    except Exception:
        stop_event.set()


async def _wait_any_task_or_stop(
    tasks: list[asyncio.Task[Any]],
    stop_event: asyncio.Event,
) -> None:
    stop_task = asyncio.get_running_loop().create_task(stop_event.wait())
    all_tasks = {*tasks, stop_task}
    try:
        await asyncio.wait(all_tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in all_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*all_tasks, return_exceptions=True)


# ------------------------------------------------------------------------------
# Public entrypoints
# ------------------------------------------------------------------------------


async def async_run_guest_tray_agent(
    *,
    vsock_port: int | None = None,
    stdio: bool = False,
    debug: bool = False,
    bus: Any | None = None,
    bus_address: str | None = None,
    channel: WireChannel | None = None,
    stop_event: asyncio.Event | None = None,
    install_signal_handlers: bool = True,
    monitor_stdin_eof: bool | None = None,
    stdin_eof_reader: asyncio.StreamReader | None = None,
) -> int:
    use_vsock = vsock_port is not None
    prefixed_frames = not use_vsock
    stop_ev = stop_event if stop_event is not None else asyncio.Event()
    loop = asyncio.get_running_loop()

    installed_signals: list[signal.Signals] = []
    if install_signal_handlers:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop_ev.set)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    owns_bus = bus is None
    if bus is None:
        try:
            bus = await MessageBus(
                bus_type=BusType.SESSION,
                bus_address=bus_address,
            ).connect()
        except Exception as exc:
            _log_stderr(f"Failed to connect to guest session D-Bus: {exc}")
            for sig in installed_signals:
                with contextlib.suppress(Exception):
                    loop.remove_signal_handler(sig)
            return 1

    owns_channel = channel is None
    monitor_reader: asyncio.StreamReader | None = None
    try:
        if channel is None:
            if use_vsock:
                assert vsock_port is not None
                try:
                    channel = await connect_vsock_channel(vsock_port)
                except OSError as exc:
                    _log_stderr(
                        f"Failed to connect to host AF_VSOCK (CID {VMADDR_CID_HOST}, "
                        f"port {vsock_port}): {exc}"
                    )
                    return 1
            else:
                stdin_reader = await _create_stdin_stream_reader()
                if stdin_reader is None:
                    _log_stderr("stdin is not available for stdio tray bridge")
                    return 1
                channel = StreamWireChannel(stdin_reader, _make_stdout_writer(stop_ev))
                _log_stderr("Running guest tray agent in stdio mode (SSH)")

        def _emit(event: protocol.TrayGuestEvent) -> None:
            if stop_ev.is_set():
                return
            try:
                payload = (
                    protocol.encode_tray_event(event)
                    if prefixed_frames
                    else protocol.encode_jsonl(event)
                )
                channel.write_line(payload)
            except Exception as exc:
                _log_stderr(f"Failed to send tray event: {exc}")
                stop_ev.set()

        agent = GuestTrayAgent(bus, _emit, debug=debug)
        await agent.start()

        should_monitor = monitor_stdin_eof
        if should_monitor is None:
            should_monitor = False
            if use_vsock:
                try:
                    should_monitor = should_monitor_stdin(os.fstat(0).st_mode)
                except OSError:
                    should_monitor = False
        if should_monitor:
            monitor_reader = stdin_eof_reader
            if monitor_reader is None:
                monitor_reader = await _create_stdin_stream_reader()

        tasks: list[asyncio.Task[Any]] = [
            loop.create_task(_reader_loop(channel, stop_ev, agent))
        ]
        if monitor_reader is not None:
            tasks.append(loop.create_task(_stdin_eof_watcher(monitor_reader, stop_ev)))
        try:
            await _wait_any_task_or_stop(tasks, stop_ev)
        finally:
            await agent.shutdown()
        return 0
    finally:
        if owns_channel and channel is not None:
            with contextlib.suppress(Exception):
                await channel.close()
        if owns_bus and bus is not None:
            with contextlib.suppress(Exception):
                bus.disconnect()
        for sig in installed_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(sig)


def run_guest_tray_agent(
    *,
    vsock_port: int | None = None,
    stdio: bool = False,
    debug: bool = False,
) -> int:
    try:
        return asyncio.run(
            async_run_guest_tray_agent(
                vsock_port=vsock_port,
                stdio=stdio,
                debug=debug,
            )
        )
    except KeyboardInterrupt:
        return 0
