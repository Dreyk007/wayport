# SPDX-License-Identifier: GPL-3.0-or-later
"""Round-trip and framing tests for msgspec wire protocol schemas."""

from __future__ import annotations

import json

import pytest

from wayport import protocol
from wayport.constants import ProtocolError


def _rich_tray_state() -> protocol.TrayItemStateWire:
    return protocol.TrayItemStateWire(
        Category="ApplicationStatus",
        Id="firefox",
        Title="Firefox",
        Status="NeedsAttention",
        WindowId=12345,
        IconName="firefox",
        IconPixmap=[protocol.PixmapFrame(w=48, h=48, b64="AAAA")],
        OverlayIconName="emblem",
        OverlayIconPixmap=[protocol.PixmapFrame(w=16, h=16, b64="BBBB")],
        AttentionIconName="attention",
        AttentionIconPixmap=[protocol.PixmapFrame(w=32, h=32, b64="CCCC")],
        AttentionMovieName="",
        ToolTip=protocol.ToolTipWire(
            icon_name="firefox",
            pixmaps=[protocol.PixmapFrame(w=48, h=48, b64="DDDD")],
            title="Firefox",
            desc="Web Browser",
        ),
        ItemIsMenu=True,
        MenuPath="/MenuBar",
        ThemeFiles={"icons/firefox.png": "EEEE"},
    )


def _rich_menu() -> protocol.MenuLayoutWire:
    return protocol.MenuLayoutWire(
        revision=7,
        root=protocol.MenuNodeWire(
            id=0,
            props={"children-display": protocol.DbusVariantWire(t="s", v="submenu")},
            children=[
                protocol.MenuNodeWire(
                    id=1,
                    props={
                        "label": protocol.DbusVariantWire(t="s", v="Open New Window"),
                        "enabled": protocol.DbusVariantWire(t="b", v=True),
                        "toggle-state": protocol.DbusVariantWire(t="i", v=-1),
                        "icon-data": protocol.DbusVariantWire(t="ay", v="iVBORw=="),
                        "big-unsigned": protocol.DbusVariantWire(t="t", v=0xFFFFFFFFFFFFFFFF),
                    },
                    children=[],
                )
            ],
        ),
    )


CONTROL_REQUESTS = [
    (protocol.PingRequest(), "ping"),
    (protocol.ListAppsRequest(), "list_apps"),
    (protocol.GetDesktopRequest(app_id="org.kde.dolphin"), "get_desktop"),
    (protocol.GetIconRequest(icon_name="firefox"), "get_icon"),
    (protocol.ExportBundleRequest(app_ids=["firefox", "gimp"]), "export_bundle"),
    (
        protocol.RunAppRequest(
            cmd=["firefox", "--mode=app"],
            vsock_port=5100,
            unix_sock="/tmp/wayport.sock",
            compression="lz4",
            no_gpu=False,
            expect_tray=True,
            env={"WAYLAND_DISPLAY": "wayland-0"},
        ),
        "run",
    ),
    (protocol.RunAppRequest(cmd=["gedit"]), "run"),
    (protocol.StartTrayRequest(vsock_port=5001), "start_tray"),
    (protocol.TerminateRequest(), "terminate"),
]


@pytest.mark.parametrize(("req", "expected_op"), CONTROL_REQUESTS)
def test_control_request_roundtrip(req, expected_op):
    raw = protocol.encode_jsonl(req)
    assert raw.endswith(b"\n")
    payload = json.loads(raw)
    assert payload["op"] == expected_op

    decoded = protocol.decode_jsonl(raw, protocol.ControlRequest)
    assert type(decoded) is type(req)
    assert decoded == req

    decoded_str = protocol.decode_jsonl(raw.decode("utf-8"), protocol.ControlRequest)
    assert decoded_str == req


def test_control_request_compression_literal_validated():
    with pytest.raises(ProtocolError):
        protocol.decode_jsonl(
            b'{"op":"run","cmd":["firefox"],"compression":"invalid"}',
            protocol.ControlRequest,
        )


RESPONSES = [
    (protocol.PingResponse(), protocol.PingResponse),
    (
        protocol.PingResponse(
            ok=True,
            version="0.3.0-dev",
            build_id="abc123def456",
            arch="x86_64",
            uid=1000,
            runtime_dir="/run/user/1000",
            vsock_cid=3,
            capabilities=["export_bundle", "run"],
        ),
        protocol.PingResponse,
    ),
    (
        protocol.ListAppsResponse(apps=[protocol.AppEntry(id="firefox", name="Firefox")]),
        protocol.ListAppsResponse,
    ),
    (protocol.AppEntry(id="gimp", name="GIMP"), protocol.AppEntry),
    (protocol.DesktopResponse(content="[Desktop Entry]\nName=Demo\n"), protocol.DesktopResponse),
    (protocol.IconResponse(ext=".svg", b64="PHN2Zz4="), protocol.IconResponse),
    (
        protocol.ExportBundleResponse(
            items=[
                protocol.ExportedAppItem(
                    app_id="firefox",
                    desktop_content="[Desktop Entry]\n",
                    icon_name="firefox",
                    icon=protocol.ExportedIconData(ext=".png", b64="iVBORw=="),
                )
            ],
            missing=["ghost"],
        ),
        protocol.ExportBundleResponse,
    ),
    (protocol.ErrorResponse(error="Desktop file not found"), protocol.ErrorResponse),
]


@pytest.mark.parametrize(("resp", "resp_type"), RESPONSES)
def test_control_response_roundtrip(resp, resp_type):
    raw = protocol.encode_jsonl(resp)
    assert raw.endswith(b"\n")
    decoded = protocol.decode_jsonl(raw, resp_type)
    assert type(decoded) is resp_type
    assert decoded == resp


STREAM_EVENTS = [
    (protocol.StartedEvent(pid=4242), "started"),
    (protocol.StartedEvent(pid=7, ok=False), "started"),
    (protocol.StdoutEvent(data="line 1\n"), "stdout"),
    (protocol.StderrEvent(data="warn\n"), "stderr"),
    (protocol.ExitEvent(code=0), "exit"),
    (protocol.ExitEvent(code=127), "exit"),
    (protocol.ErrorEvent(error="spawn failed"), "error"),
    (protocol.ErrorEvent(error="spawn failed", ok=True), "error"),
]


@pytest.mark.parametrize(("event", "expected_tag"), STREAM_EVENTS)
def test_control_stream_event_roundtrip(event, expected_tag):
    raw = protocol.encode_jsonl(event)
    payload = json.loads(raw)
    assert payload["event"] == expected_tag

    decoded = protocol.decode_jsonl(raw, protocol.ControlStreamEvent)
    assert type(decoded) is type(event)
    assert decoded == event


TRAY_GUEST_EVENTS = [
    (
        protocol.TrayItemAddedEvent(key="app::1", state=_rich_tray_state(), menu=_rich_menu()),
        "item_added",
    ),
    (
        protocol.TrayItemAddedEvent(key="app::2", state=protocol.TrayItemStateWire()),
        "item_added",
    ),
    (
        protocol.TrayItemUpdatedEvent(key="app::1", state=_rich_tray_state()),
        "item_updated",
    ),
    (protocol.TrayMenuUpdatedEvent(key="app::1", menu=_rich_menu()), "menu_updated"),
    (protocol.TrayItemRemovedEvent(key="app::1"), "item_removed"),
    (
        protocol.NotificationWireEvent(
            id=101,
            replaces_id=99,
            app_name="Mail",
            app_icon="mail",
            summary="New mail",
            body="Hello",
            timeout=5000,
        ),
        "notify",
    ),
    (protocol.NotificationWireEvent(id=1), "notify"),
]


@pytest.mark.parametrize(("event", "expected_tag"), TRAY_GUEST_EVENTS)
def test_tray_guest_event_roundtrip(event, expected_tag):
    framed = protocol.encode_tray_event(event)
    assert framed.startswith(protocol.TRAY_JSON_PREFIX_BYTES)
    assert framed.endswith(b"\n")
    payload = json.loads(framed[len(protocol.TRAY_JSON_PREFIX_BYTES):])
    assert payload["event"] == expected_tag

    decoded = protocol.try_decode_tray_line(framed)
    assert type(decoded) is type(event)
    assert decoded == event

    decoded_str = protocol.try_decode_tray_line(framed.decode("utf-8"))
    assert decoded_str == event


TRAY_HOST_COMMANDS = [
    (protocol.ActivateCmd(key="app::1", x=10, y=20), "Activate"),
    (protocol.ActivateCmd(key="app::2"), "Activate"),
    (protocol.SecondaryActivateCmd(key="app::1", x=1, y=2), "SecondaryActivate"),
    (protocol.ContextMenuCmd(key="app::1", x=3, y=4), "ContextMenu"),
    (protocol.ScrollCmd(key="app::1", delta=-120, orientation="horizontal"), "Scroll"),
    (protocol.ScrollCmd(key="app::1", delta=120), "Scroll"),
    (protocol.ProvideTokenCmd(key="app::1", token="xdg-token-1"), "ProvideXdgActivationToken"),
    (protocol.AboutToShowCmd(key="app::1", menu_id=42), "AboutToShow"),
    (
        protocol.MenuEventCmd(key="app::1", menu_id=42, event_id="clicked", timestamp=123456),
        "MenuEvent",
    ),
    (protocol.MenuEventCmd(key="app::1", menu_id=42, event_id="opened"), "MenuEvent"),
    (protocol.MenuEventCmd(key="app::1", menu_id=42, event_id="closed"), "MenuEvent"),
    (protocol.MenuEventCmd(key="app::1", menu_id=42, event_id="hovered"), "MenuEvent"),
]


@pytest.mark.parametrize(("cmd", "expected_tag"), TRAY_HOST_COMMANDS)
def test_tray_host_command_roundtrip(cmd, expected_tag):
    raw = protocol.encode_jsonl(cmd)
    payload = json.loads(raw)
    assert payload["cmd"] == expected_tag

    decoded = protocol.decode_jsonl(raw, protocol.TrayHostCommand)
    assert type(decoded) is type(cmd)
    assert decoded == cmd


@pytest.mark.parametrize(
    ("tag", "value"),
    [
        ("u", 0xFFFFFFFF),
        ("x", 2**62),
        ("t", 0xFFFFFFFFFFFFFFFF),
        ("x", -(2**63)),
        ("i", -1),
        ("i", 0),
        ("b", True),
        ("d", 3.5),
        ("s", "hello"),
        ("ay", "AA=="),
        ("aas", [["a", "b"], ["c"]]),
    ],
)
def test_dbus_variant_wire_roundtrip(tag, value):
    variant = protocol.DbusVariantWire(t=tag, v=value)
    raw = protocol.encode_jsonl(variant)
    decoded = protocol.decode_jsonl(raw, protocol.DbusVariantWire)
    assert decoded.t == tag
    assert decoded.v == value
    assert isinstance(decoded.v, type(value))


@pytest.mark.parametrize("value", [0xFFFFFFFF, 2**62, 2**63, 0xFFFFFFFFFFFFFFFF, -(2**63)])
def test_dbus_variant_wire_wide_integers_stay_json_numbers(value):
    variant = protocol.DbusVariantWire(t="i", v=value)
    raw = protocol.encode_jsonl(variant)
    assert str(value).encode("ascii") in raw

    decoded = protocol.decode_jsonl(raw, protocol.DbusVariantWire)
    assert decoded.v == value
    assert not isinstance(decoded.v, str)
    assert not isinstance(decoded.v, float)


@pytest.mark.parametrize(
    "line",
    [
        "plain log line\n",
        "",
        "   \n",
        "INFO TRAY_JSON: but not a prefix\n",
        b"debug output\n",
        b"",
        b"  \r\n",
    ],
)
def test_try_decode_tray_line_ignores_non_prefixed_output(line):
    assert protocol.try_decode_tray_line(line) is None


@pytest.mark.parametrize(
    "bad",
    [
        "TRAY_JSON:{bad}",
        b"TRAY_JSON:{bad}",
        "  TRAY_JSON:{bad}\n",
        'TRAY_JSON:{"event":"unknown"}',
        'TRAY_JSON:{"event":"notify"}',
        "TRAY_JSON:",
        b"TRAY_JSON:",
    ],
)
def test_try_decode_tray_line_raises_on_malformed_prefixed_output(bad):
    with pytest.raises(ProtocolError):
        protocol.try_decode_tray_line(bad)


def test_decode_jsonl_raises_protocol_error_on_invalid_payload():
    with pytest.raises(ProtocolError):
        protocol.decode_jsonl(b"{bad", protocol.PingRequest)
    with pytest.raises(ProtocolError):
        protocol.decode_jsonl(b'{"op":"run","cmd":"not-a-list"}', protocol.ControlRequest)
    with pytest.raises(ProtocolError):
        protocol.decode_jsonl(b'{"op":"unknown"}', protocol.ControlRequest)


# ------------------------------------------------------------------------------
# Round 2 review regressions (R1-3 protocol contract additions)
# ------------------------------------------------------------------------------


def test_run_app_request_cross_stage_fields_and_roundtrip():
    defaults = protocol.RunAppRequest(cmd=["firefox"])
    assert defaults.enable_portal_routing is True
    assert defaults.enable_singleton_takeover is True
    assert defaults.vulkan_use_lvp is True
    assert defaults.guest_locale == "C.UTF-8"
    assert defaults.debug is False

    req = protocol.RunAppRequest(
        cmd=["firefox", "--mode=app"],
        vsock_port=5100,
        compression="zstd",
        no_gpu=False,
        expect_tray=True,
        env={"A": "B"},
        enable_portal_routing=False,
        enable_singleton_takeover=False,
        vulkan_use_lvp=False,
        guest_locale="de_DE.UTF-8",
        debug=True,
    )
    decoded = protocol.decode_jsonl(protocol.encode_jsonl(req), protocol.ControlRequest)
    assert decoded == req


def test_start_tray_request_debug_field_roundtrip():
    defaults = protocol.StartTrayRequest(vsock_port=5001)
    assert defaults.debug is False

    req = protocol.StartTrayRequest(vsock_port=5001, debug=True)
    decoded = protocol.decode_jsonl(protocol.encode_jsonl(req), protocol.ControlRequest)
    assert decoded == req


def test_error_event_roundtrip():
    event = protocol.ErrorEvent(error="spawn failed")
    assert event.ok is False
    raw = protocol.encode_jsonl(event)
    assert json.loads(raw) == {"event": "error", "error": "spawn failed", "ok": False}

    decoded = protocol.decode_jsonl(raw, protocol.ControlStreamEvent)
    assert decoded == event
    assert protocol.decode_stream_frame(raw) == event
    assert protocol.decode_stream_frame(raw.decode("utf-8")) == event


@pytest.mark.parametrize(
    "event",
    [
        protocol.StartedEvent(pid=123),
        protocol.StdoutEvent(data="ok\n"),
        protocol.StderrEvent(data="err\n"),
        protocol.ExitEvent(code=0),
        protocol.ErrorEvent(error="boom"),
    ],
)
def test_decode_stream_frame_accepts_events(event):
    raw = protocol.encode_jsonl(event)
    assert protocol.decode_stream_frame(raw) == event
    assert protocol.decode_stream_frame(raw.decode("utf-8")) == event


def test_decode_stream_frame_accepts_error_response():
    raw = b'{"ok":false,"error":"Desktop file not found"}\n'
    frame = protocol.decode_stream_frame(raw)
    assert isinstance(frame, protocol.ErrorResponse)
    assert frame.ok is False
    assert frame.error == "Desktop file not found"
    assert protocol.decode_stream_frame(raw.decode("utf-8")) == frame
    assert protocol.decode_stream_frame(b'{"ok":false}') == protocol.ErrorResponse()


@pytest.mark.parametrize(
    "bad",
    [
        b"{bad",
        "",
        b"",
        b"[]",
        b'"text"',
        b"null",
        b"{}",
        b'{"error":"missing event and ok"}',
        b'{"ok":true,"error":"not an error frame"}',
        b'{"event":"unknown"}',
        b'{"event":"notify","id":1}',
        b'{"event":"stdout"}',
        b'{"ok":false,"error":123}',
    ],
)
def test_decode_stream_frame_rejects_invalid_frames(bad):
    with pytest.raises(ProtocolError):
        protocol.decode_stream_frame(bad)
