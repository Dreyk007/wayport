# SPDX-License-Identifier: GPL-3.0-or-later
"""Typed msgspec wire schemas and framing helpers for wayport."""

from __future__ import annotations

import types
from typing import Any, Literal, TypeVar, cast, overload

import msgspec

from wayport.constants import CompressionMode, ProtocolError

T = TypeVar("T")

# ------------------------------------------------------------------------------
# 1. Control Plane RPC (AF_VSOCK :5000 and SSH --oneshot / --stdio)
# ------------------------------------------------------------------------------


class PingRequest(msgspec.Struct, tag_field="op", tag="ping"):
    """Health/version probe."""


class ListAppsRequest(msgspec.Struct, tag_field="op", tag="list_apps"):
    """List available desktop applications in the guest."""


class GetDesktopRequest(msgspec.Struct, tag_field="op", tag="get_desktop"):
    app_id: str


class GetIconRequest(msgspec.Struct, tag_field="op", tag="get_icon"):
    icon_name: str


class ExportBundleRequest(msgspec.Struct, tag_field="op", tag="export_bundle"):
    app_ids: list[str]


class RunAppRequest(msgspec.Struct, tag_field="op", tag="run"):
    cmd: list[str]
    vsock_port: int | None = None
    unix_sock: str | None = None
    compression: CompressionMode = "none"
    no_gpu: bool = True
    expect_tray: bool = False
    env: dict[str, str] = msgspec.field(default_factory=dict)
    enable_portal_routing: bool = True
    enable_singleton_takeover: bool = True
    vulkan_use_lvp: bool = True
    guest_locale: str = "C.UTF-8"
    debug: bool = False


class StartTrayRequest(msgspec.Struct, tag_field="op", tag="start_tray"):
    vsock_port: int
    debug: bool = False


class TerminateRequest(msgspec.Struct, tag_field="op", tag="terminate"):
    """Terminate an active streaming session."""


ControlRequest = (
    PingRequest
    | ListAppsRequest
    | GetDesktopRequest
    | GetIconRequest
    | ExportBundleRequest
    | RunAppRequest
    | StartTrayRequest
    | TerminateRequest
)

# ------------------------------------------------------------------------------
# Control responses
# ------------------------------------------------------------------------------


class PingResponse(msgspec.Struct):
    ok: bool = True
    version: str = ""
    build_id: str = ""
    arch: str = ""
    uid: int = 0
    runtime_dir: str = ""
    vsock_cid: int | None = None
    capabilities: list[str] = msgspec.field(default_factory=list)


class AppEntry(msgspec.Struct):
    id: str
    name: str


class ListAppsResponse(msgspec.Struct):
    ok: bool = True
    apps: list[AppEntry] = msgspec.field(default_factory=list)


class DesktopResponse(msgspec.Struct):
    ok: bool = True
    content: str = ""


class IconResponse(msgspec.Struct):
    ok: bool = True
    ext: str = ""
    b64: str = ""


class ExportedIconData(msgspec.Struct):
    ext: str
    b64: str


class ExportedAppItem(msgspec.Struct):
    app_id: str
    desktop_content: str
    icon_name: str = ""
    icon: ExportedIconData | None = None


class ExportBundleResponse(msgspec.Struct):
    ok: bool = True
    items: list[ExportedAppItem] = msgspec.field(default_factory=list)
    missing: list[str] = msgspec.field(default_factory=list)


class ErrorResponse(msgspec.Struct):
    ok: bool = False
    error: str = ""


# ------------------------------------------------------------------------------
# Streaming events
# ------------------------------------------------------------------------------


class StartedEvent(msgspec.Struct, tag_field="event", tag="started"):
    pid: int
    ok: bool = True


class StdoutEvent(msgspec.Struct, tag_field="event", tag="stdout"):
    data: str


class StderrEvent(msgspec.Struct, tag_field="event", tag="stderr"):
    data: str


class ExitEvent(msgspec.Struct, tag_field="event", tag="exit"):
    code: int


class ErrorEvent(msgspec.Struct, tag_field="event", tag="error"):
    error: str
    ok: bool = False


ControlStreamEvent = StartedEvent | StdoutEvent | StderrEvent | ExitEvent | ErrorEvent

# ------------------------------------------------------------------------------
# 2. System Tray & Notifications Wire Protocol
# ------------------------------------------------------------------------------

DbusVariantTag = Literal["b", "i", "u", "x", "t", "d", "s", "ay", "aas"]


class DbusVariantWire(msgspec.Struct):
    """Tagged D-Bus variant preserving full-width unsigned and signed integers."""

    t: DbusVariantTag
    v: Any


class PixmapFrame(msgspec.Struct):
    w: int
    h: int
    b64: str


class ToolTipWire(msgspec.Struct):
    icon_name: str = ""
    pixmaps: list[PixmapFrame] = msgspec.field(default_factory=list)
    title: str = ""
    desc: str = ""


class MenuNodeWire(msgspec.Struct):
    id: int = 0
    props: dict[str, DbusVariantWire] = msgspec.field(default_factory=dict)
    children: list[MenuNodeWire] = msgspec.field(default_factory=list)


class MenuLayoutWire(msgspec.Struct):
    revision: int = 1
    root: MenuNodeWire = msgspec.field(default_factory=MenuNodeWire)


class TrayItemStateWire(msgspec.Struct):
    """StatusNotifierItem property snapshot exchanged between guest and host."""

    Category: str = "ApplicationStatus"
    Id: str = "vm-app"
    Title: str = ""
    Status: str = "Active"
    WindowId: int = 0
    IconName: str = ""
    IconPixmap: list[PixmapFrame] = msgspec.field(default_factory=list)
    OverlayIconName: str = ""
    OverlayIconPixmap: list[PixmapFrame] = msgspec.field(default_factory=list)
    AttentionIconName: str = ""
    AttentionIconPixmap: list[PixmapFrame] = msgspec.field(default_factory=list)
    AttentionMovieName: str = ""
    ToolTip: ToolTipWire = msgspec.field(default_factory=ToolTipWire)
    ItemIsMenu: bool = False
    MenuPath: str = ""
    ThemeFiles: dict[str, str] | None = None


# Guest -> Host events (tag_field="event")


class TrayItemAddedEvent(msgspec.Struct, tag_field="event", tag="item_added"):
    key: str
    state: TrayItemStateWire
    menu: MenuLayoutWire | None = None


class TrayItemUpdatedEvent(msgspec.Struct, tag_field="event", tag="item_updated"):
    key: str
    state: TrayItemStateWire


class TrayMenuUpdatedEvent(msgspec.Struct, tag_field="event", tag="menu_updated"):
    key: str
    menu: MenuLayoutWire


class TrayItemRemovedEvent(msgspec.Struct, tag_field="event", tag="item_removed"):
    key: str


class NotificationWireEvent(msgspec.Struct, tag_field="event", tag="notify"):
    id: int
    replaces_id: int = 0
    app_name: str = ""
    app_icon: str = ""
    summary: str = ""
    body: str = ""
    timeout: int = -1


TrayGuestEvent = (
    TrayItemAddedEvent
    | TrayItemUpdatedEvent
    | TrayMenuUpdatedEvent
    | TrayItemRemovedEvent
    | NotificationWireEvent
)

# Host -> Guest commands (tag_field="cmd")


class ActivateCmd(msgspec.Struct, tag_field="cmd", tag="Activate"):
    key: str
    x: int = 0
    y: int = 0


class SecondaryActivateCmd(msgspec.Struct, tag_field="cmd", tag="SecondaryActivate"):
    key: str
    x: int = 0
    y: int = 0


class ContextMenuCmd(msgspec.Struct, tag_field="cmd", tag="ContextMenu"):
    key: str
    x: int = 0
    y: int = 0


class ScrollCmd(msgspec.Struct, tag_field="cmd", tag="Scroll"):
    key: str
    delta: int
    orientation: str = "vertical"


class ProvideTokenCmd(msgspec.Struct, tag_field="cmd", tag="ProvideXdgActivationToken"):
    key: str
    token: str


class AboutToShowCmd(msgspec.Struct, tag_field="cmd", tag="AboutToShow"):
    key: str
    menu_id: int


class MenuEventCmd(msgspec.Struct, tag_field="cmd", tag="MenuEvent"):
    key: str
    menu_id: int
    event_id: Literal["clicked", "opened", "closed", "hovered"]
    timestamp: int = 0


TrayHostCommand = (
    ActivateCmd
    | SecondaryActivateCmd
    | ContextMenuCmd
    | ScrollCmd
    | ProvideTokenCmd
    | AboutToShowCmd
    | MenuEventCmd
)

# ------------------------------------------------------------------------------
# 3. Framing helpers
# ------------------------------------------------------------------------------

TRAY_JSON_PREFIX = "TRAY_JSON:"
TRAY_JSON_PREFIX_BYTES = b"TRAY_JSON:"


def encode_jsonl(msg: Any) -> bytes:
    """Encodes a value as compact UTF-8 JSON terminated by a newline."""
    return msgspec.json.encode(msg) + b"\n"


@overload
def decode_jsonl(raw: bytes | str, type_: type[T]) -> T: ...


@overload
def decode_jsonl(raw: bytes | str, type_: types.UnionType) -> Any: ...


def decode_jsonl(raw: bytes | str, type_: Any) -> Any:
    """Decodes one JSON value, raising ProtocolError on malformed input."""
    try:
        return msgspec.json.decode(raw, type=type_)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise ProtocolError(f"Invalid JSON wire payload: {exc}") from exc


def encode_tray_event(ev: TrayGuestEvent) -> bytes:
    """Encodes a guest tray event with the TRAY_JSON: line prefix."""
    return TRAY_JSON_PREFIX_BYTES + encode_jsonl(ev)


def try_decode_tray_line(raw: bytes | str) -> TrayGuestEvent | None:
    """Decodes a TRAY_JSON: line, or returns None for unrelated log output."""
    if isinstance(raw, bytes):
        stripped = raw.strip()
        if not stripped.startswith(TRAY_JSON_PREFIX_BYTES):
            return None
        return cast(
            TrayGuestEvent,
            decode_jsonl(stripped[len(TRAY_JSON_PREFIX_BYTES):], TrayGuestEvent),
        )
    stripped_text = raw.strip()
    if not stripped_text.startswith(TRAY_JSON_PREFIX):
        return None
    return cast(
        TrayGuestEvent,
        decode_jsonl(stripped_text[len(TRAY_JSON_PREFIX):], TrayGuestEvent),
    )


def decode_stream_frame(raw: bytes | str) -> ControlStreamEvent | ErrorResponse:
    """Decodes a control streaming frame: a tagged event or untagged ErrorResponse."""
    try:
        obj = msgspec.json.decode(raw)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise ProtocolError(f"Invalid streaming RPC frame: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError("Invalid streaming RPC frame: expected a JSON object")
    if "event" in obj:
        return cast(ControlStreamEvent, decode_jsonl(raw, ControlStreamEvent))
    if obj.get("ok") is False:
        return decode_jsonl(raw, ErrorResponse)
    raise ProtocolError(
        "Invalid streaming RPC frame: missing 'event' field and 'ok' is not false"
    )
