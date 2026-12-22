# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 4 tests for the async dbus-fast guest tray and notifications agent."""

import asyncio
import base64
import contextlib
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path
from typing import Annotated, Any

import pytest
from dbus_fast import (
    Message,
    MessageType,
    PropertyAccess,
    Variant,
)
from dbus_fast.aio import MessageBus
from dbus_fast.annotations import (
    DBusBool,
    DBusInt32,
    DBusSignature,
    DBusStr,
    DBusUInt32,
    DBusVariant,
)
from dbus_fast.service import ServiceInterface, dbus_property, method
from dbus_fast.service import signal as dbus_signal

from wayport import __version__, protocol
from wayport.guest import tray_agent
from wayport.guest.tray_agent import (
    DBUS_CALL_TIMEOUT_SEC,
    GuestProcInfo,
    GuestTrayAgent,
    NotificationsInterface,
    ScreenSaverInterface,
    StreamWireChannel,
    ThemeSnapshotCache,
    async_run_guest_tray_agent,
    dbus_variant_to_wire,
    decode_host_command_line,
    is_ignored_process_name,
    is_ignored_tray_id,
    is_quit_label,
    parse_sni_service_ref,
    serialize_pixmaps,
    should_monitor_stdin,
    split_item_service_and_path,
)
from wayport.host.tray_daemon import wire_variant_to_dbus

DBusStrList = Annotated[list[str], DBusSignature("as")]
DBusPixmapList = Annotated[list[tuple[int, int, bytes]], DBusSignature("a(iiay)")]
DBusToolTip = Annotated[
    tuple[str, list[tuple[int, int, bytes]], str, str],
    DBusSignature("(sa(iiay)ss)"),
]
DBusObjectPath = Annotated[str, DBusSignature("o")]
DBusMenuNodeTuple = tuple[int, dict[str, Variant], list[Variant]]
DBusMenuLayout = Annotated[tuple[int, DBusMenuNodeTuple], DBusSignature("u(ia{sv}av)")]


@pytest.fixture
def dbus_address() -> Any:
    if shutil.which("dbus-daemon") is None:
        pytest.skip("dbus-daemon is not available")
    proc = subprocess.Popen(
        ["dbus-daemon", "--session", "--nofork", "--print-address=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert proc.stdout is not None
    address = proc.stdout.readline().strip()
    try:
        yield address
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


async def _wait_until(predicate: Any, timeout: float = 3.0, message: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {message}")


async def _wait_service_owned(bus: MessageBus, name: str, timeout: float = 3.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reply = await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="GetNameOwner",
                signature="s",
                body=[name],
            )
        )
        if reply.message_type == MessageType.METHOD_RETURN and reply.body:
            return str(reply.body[0])
        await asyncio.sleep(0.01)
    raise AssertionError(f"D-Bus name {name} was not claimed in time")


async def _wait_service_released(bus: MessageBus, name: str, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reply = await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="GetNameOwner",
                signature="s",
                body=[name],
            )
        )
        if reply.message_type == MessageType.ERROR:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"D-Bus name {name} was not released in time")


# ------------------------------------------------------------------------------
# DbusVariantWire marshaling / unmarshaling (zero overflow)
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("variant", "expected_tag", "expected_value"),
    [
        (Variant("b", True), "b", True),
        (Variant("i", -5), "i", -5),
        (Variant("n", -1234), "i", -1234),
        (Variant("h", 7), "i", 7),
        (Variant("u", 0xFFFFFFFF), "u", 0xFFFFFFFF),
        (Variant("q", 65535), "u", 65535),
        (Variant("y", 255), "u", 255),
        (Variant("x", -(2**63)), "x", -(2**63)),
        (Variant("t", 0xFFFFFFFFFFFFFFFF), "t", 0xFFFFFFFFFFFFFFFF),
        (Variant("d", 2.5), "d", 2.5),
        (Variant("s", "hello"), "s", "hello"),
        (Variant("o", "/MenuBar"), "s", "/MenuBar"),
        (Variant("g", "a{sv}"), "s", "a{sv}"),
        (Variant("ay", b"\x00\xff"), "ay", base64.b64encode(b"\x00\xff").decode("ascii")),
        (Variant("aas", [["a", "b"], ["c"]]), "aas", [["a", "b"], ["c"]]),
    ],
)
def test_dbus_variant_to_wire_all_tags(
    variant: Variant,
    expected_tag: str,
    expected_value: Any,
) -> None:
    wire = dbus_variant_to_wire(variant)
    assert isinstance(wire, protocol.DbusVariantWire)
    assert wire.t == expected_tag
    assert wire.v == expected_value
    if expected_tag == "u":
        assert 0 <= wire.v <= 0xFFFFFFFF
    if expected_tag == "x":
        assert -(2**63) <= wire.v <= 2**63 - 1
    if expected_tag == "t":
        assert 0 <= wire.v <= 0xFFFFFFFFFFFFFFFF


def test_dbus_variant_to_wire_unknown_signature_fallback() -> None:
    wire = dbus_variant_to_wire(Variant("(ii)", (1, 2)))
    assert wire.t == "s"
    assert wire.v == "(1, 2)"


@pytest.mark.parametrize(
    ("wire", "expected_signature", "expected_value"),
    [
        (protocol.DbusVariantWire(t="b", v=True), "b", True),
        (protocol.DbusVariantWire(t="i", v=-5), "i", -5),
        (protocol.DbusVariantWire(t="u", v=0xFFFFFFFF), "u", 0xFFFFFFFF),
        (protocol.DbusVariantWire(t="u", v=-1), "u", 0xFFFFFFFF),
        (protocol.DbusVariantWire(t="x", v=-(2**63)), "x", -(2**63)),
        (
            protocol.DbusVariantWire(t="t", v=0xFFFFFFFFFFFFFFFF),
            "t",
            0xFFFFFFFFFFFFFFFF,
        ),
        (protocol.DbusVariantWire(t="d", v=1.25), "d", 1.25),
        (protocol.DbusVariantWire(t="s", v="hello"), "s", "hello"),
        (
            protocol.DbusVariantWire(
                t="ay",
                v=base64.b64encode(b"\x01\x02").decode("ascii"),
            ),
            "ay",
            b"\x01\x02",
        ),
        (protocol.DbusVariantWire(t="aas", v=[["x", "y"]]), "aas", [["x", "y"]]),
    ],
)
def test_wire_variant_to_dbus_all_tags(
    wire: protocol.DbusVariantWire,
    expected_signature: str,
    expected_value: Any,
) -> None:
    variant = wire_variant_to_dbus(wire)
    assert isinstance(variant, Variant)
    assert str(variant.signature) == expected_signature
    assert variant.value == expected_value


def test_wire_variant_full_width_json_roundtrip() -> None:
    node = protocol.MenuNodeWire(
        id=1,
        props={
            "count": dbus_variant_to_wire(Variant("u", 0xFFFFFFFF)),
            "offset": dbus_variant_to_wire(Variant("x", -(2**63))),
            "big": dbus_variant_to_wire(Variant("t", 0xFFFFFFFFFFFFFFFF)),
            "ratio": dbus_variant_to_wire(Variant("d", 1.5)),
            "blob": dbus_variant_to_wire(Variant("ay", b"\x01\x02")),
            "rows": dbus_variant_to_wire(Variant("aas", [["a", "b"]])),
        },
    )
    encoded = protocol.encode_jsonl(protocol.MenuLayoutWire(revision=3, root=node))
    decoded = protocol.decode_jsonl(encoded, protocol.MenuLayoutWire)
    root = decoded.root
    assert root.props["count"].v == 0xFFFFFFFF
    assert root.props["offset"].v == -(2**63)
    assert root.props["big"].v == 0xFFFFFFFFFFFFFFFF
    assert root.props["ratio"].v == 1.5
    assert root.props["blob"].v == base64.b64encode(b"\x01\x02").decode("ascii")
    assert root.props["rows"].v == [["a", "b"]]


# ------------------------------------------------------------------------------
# PERF-4 theme deduplication, symlink rejection, and caps
# ------------------------------------------------------------------------------


def _make_theme_props(theme_dir: Path) -> dict[str, Any]:
    return {
        "Id": Variant("s", "demo"),
        "Title": Variant("s", "Demo"),
        "Category": Variant("s", "ApplicationStatus"),
        "Status": Variant("s", "Active"),
        "WindowId": Variant("i", 0),
        "IconName": Variant("s", "demo-icon"),
        "IconThemePath": Variant("s", str(theme_dir)),
        "IconPixmap": Variant("a(iiay)", []),
        "OverlayIconName": Variant("s", ""),
        "OverlayIconPixmap": Variant("a(iiay)", []),
        "AttentionIconName": Variant("s", ""),
        "AttentionIconPixmap": Variant("a(iiay)", []),
        "AttentionMovieName": Variant("s", ""),
        "ToolTip": Variant("(sa(iiay)ss)", ("", [], "Demo", "desc")),
        "ItemIsMenu": Variant("b", False),
        "Menu": Variant("o", "/MenuBar"),
    }


def test_perf4_theme_file_deduplication(tmp_path: Path) -> None:
    theme_dir = tmp_path / "theme"
    theme_dir.mkdir()
    icon_file = theme_dir / "demo-icon.png"
    icon_file.write_bytes(b"\x89PNG first-version")
    agent = GuestTrayAgent(bus=None, emit=lambda ev: None)
    props = _make_theme_props(theme_dir)
    key = ":1.5/StatusNotifierItem"

    first = agent.build_state_for_props(key, props, force_theme=True)
    assert first.ThemeFiles == {
        "demo-icon.png": base64.b64encode(b"\x89PNG first-version").decode("ascii")
    }
    assert key in agent.last_sent_theme_digest
    assert len(agent.last_sent_theme_digest[key]) == 64

    second = agent.build_state_for_props(key, props)
    assert second.ThemeFiles is None

    icon_file.write_bytes(b"\x89PNG second-version-longer")
    stat_result = icon_file.stat()
    os.utime(
        icon_file,
        ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000_000),
    )
    third = agent.build_state_for_props(key, props)
    assert third.ThemeFiles is not None
    assert third.ThemeFiles["demo-icon.png"] == base64.b64encode(
        b"\x89PNG second-version-longer"
    ).decode("ascii")

    extra = theme_dir / "extra.svg"
    extra.write_bytes(b"<svg/>")
    fourth = agent.build_state_for_props(key, props)
    assert fourth.ThemeFiles is not None
    assert set(fourth.ThemeFiles) == {"demo-icon.png", "extra.svg"}

    fifth = agent.build_state_for_props(key, props)
    assert fifth.ThemeFiles is None


def test_perf4_theme_collector_rejects_escaping_symlink_and_caps(tmp_path: Path) -> None:
    theme_dir = tmp_path / "theme"
    theme_dir.mkdir()
    outside_file = tmp_path / "outside.png"
    outside_file.write_bytes(b"secret")
    (theme_dir / "evil.png").symlink_to(outside_file)
    (theme_dir / "good.png").write_bytes(b"ok")
    for index in range(5):
        (theme_dir / f"extra-{index}.png").write_bytes(b"x")

    snapshot = ThemeSnapshotCache(max_theme_files=2).snapshot(
        "k",
        str(theme_dir),
        "",
        force=True,
    )
    assert snapshot is not None
    assert len(snapshot) == 2
    assert "evil.png" not in snapshot

    everything = ThemeSnapshotCache().snapshot("k2", str(theme_dir), "", force=True)
    assert everything is not None
    assert "evil.png" not in everything
    assert "good.png" in everything


def test_theme_snapshot_cache_without_theme_files_returns_empty_dict() -> None:
    cache = ThemeSnapshotCache()
    first = cache.snapshot("k", "", "missing-icon", force=True)
    assert first == {}
    assert cache.snapshot("k", "", "missing-icon") is None
    cache.clear("k")
    assert cache.snapshot("k", "", "missing-icon") == {}


# ------------------------------------------------------------------------------
# PERF-4 timeout resilience
# ------------------------------------------------------------------------------


class _HangingBus:
    def __init__(self) -> None:
        self.calls = 0

    async def call(self, message: Message) -> Message:
        self.calls += 1
        await asyncio.sleep(30)
        raise AssertionError("unreachable")

    def send(self, message: Message) -> Any:
        raise AssertionError("fire-and-forget send is not expected here")


async def test_perf4_timeout_resilience_default_1_5s() -> None:
    assert DBUS_CALL_TIMEOUT_SEC == 1.5
    bus = _HangingBus()
    agent = GuestTrayAgent(bus=bus, emit=lambda ev: None)
    started = time.monotonic()
    result = await agent.fetch_sni_state(
        "k",
        ":1.42",
        "/StatusNotifierItem",
        force_theme=True,
    )
    elapsed = time.monotonic() - started
    assert result is None
    assert 1.4 <= elapsed < 2.5
    assert bus.calls >= 1


async def test_perf4_timeout_resilience_menu_and_loop_responsive() -> None:
    agent = GuestTrayAgent(bus=_HangingBus(), emit=lambda ev: None, call_timeout=0.05)
    started = time.monotonic()
    layout_task = asyncio.create_task(agent.fetch_menu_layout(":1.42", "/MenuBar"))
    for _ in range(3):
        await asyncio.sleep(0.01)
    layout = await layout_task
    elapsed = time.monotonic() - started
    assert layout is None
    assert elapsed < 0.5
    state = await asyncio.wait_for(
        agent.fetch_sni_state("k", ":1.42", "/StatusNotifierItem"),
        timeout=1.0,
    )
    assert state is None


# ------------------------------------------------------------------------------
# BUG-9 Notifications replaces_id + monotonic uint32 IDs
# ------------------------------------------------------------------------------


def test_bug9_notifications_notify_replaces_id_and_monotonic_ids() -> None:
    events: list[protocol.TrayGuestEvent] = []
    iface = NotificationsInterface(events.append)

    assert iface.notify_impl("App", 0, "icon", "First", "Body", -1) == 1
    assert iface.notify_impl("App", 0, "icon", "Second", "Body", 5000) == 2
    assert iface.notify_impl("App", 1, "icon", "Replacement", "Body", -1) == 1

    assert len(events) == 3
    first, second, third = events
    assert isinstance(first, protocol.NotificationWireEvent)
    assert isinstance(second, protocol.NotificationWireEvent)
    assert isinstance(third, protocol.NotificationWireEvent)
    assert first == protocol.NotificationWireEvent(
        id=1,
        replaces_id=0,
        app_name="App",
        app_icon="icon",
        summary="First",
        body="Body",
        timeout=-1,
    )
    assert second.id == 2
    assert second.replaces_id == 0
    assert second.timeout == 5000
    assert third.id == 1
    assert third.replaces_id == 1
    assert third.summary == "Replacement"

    assert iface.GetCapabilities.__wrapped__(iface) == ["body", "body-markup"]
    assert iface.GetServerInformation.__wrapped__(iface) == (
        "wayport",
        "wayport",
        __version__,
        "1.2",
    )
    assert iface.Notify.__wrapped__(
        iface,
        "App",
        0,
        "",
        "Wrapped",
        "",
        [],
        {},
        -1,
    ) == 3


def test_screen_saver_stub_inhibit_and_get_active() -> None:
    counter = [1000]
    first = ScreenSaverInterface(counter)
    second = ScreenSaverInterface(counter)
    assert first.Inhibit.__wrapped__(first, "app", "reason") == 1001
    assert second.Inhibit.__wrapped__(second, "app", "reason") == 1002
    assert first.GetActive.__wrapped__(first) is False


# ------------------------------------------------------------------------------
# Small helper coverage
# ------------------------------------------------------------------------------


def test_bug9_stdin_lifecycle_channel_detection() -> None:
    assert should_monitor_stdin(stat.S_IFIFO | 0o600) is True
    assert should_monitor_stdin(stat.S_IFSOCK | 0o600) is True
    assert should_monitor_stdin(stat.S_IFCHR | 0o666) is False
    assert should_monitor_stdin(stat.S_IFREG | 0o644) is False


def test_filtering_menu_label_and_service_ref_helpers() -> None:
    assert is_ignored_tray_id("Klipper") is True
    assert is_ignored_tray_id("ok", "Discover Notifier") is True
    assert is_ignored_tray_id("ok", "Normal App") is False
    assert is_ignored_process_name("plasmashell") is True
    assert is_ignored_process_name("org_kde_powerde") is True
    assert is_ignored_process_name("firefox") is False
    assert is_ignored_process_name("") is False

    assert is_quit_label("_Quit") is True
    assert is_quit_label("_Exit") is True
    assert is_quit_label("Close\tCtrl+Q") is True
    assert is_quit_label("_Выход") is True
    assert is_quit_label("Open Settings") is False
    assert is_quit_label("") is False

    assert parse_sni_service_ref("org.kde.StatusNotifierItem-1-1") == (
        "org.kde.StatusNotifierItem-1-1",
        "/StatusNotifierItem",
    )
    assert parse_sni_service_ref("org.kde.StatusNotifierItem-1-1/StatusNotifierItem") == (
        "org.kde.StatusNotifierItem-1-1",
        "/StatusNotifierItem",
    )
    assert parse_sni_service_ref("/StatusNotifierItem", ":1.9") == (
        ":1.9",
        "/StatusNotifierItem",
    )
    assert split_item_service_and_path(":1.9/MenuBar") == (":1.9", "/MenuBar")
    assert split_item_service_and_path(":1.9") == (":1.9", "/StatusNotifierItem")

    command = protocol.ActivateCmd(key="k", x=1, y=2)
    assert decode_host_command_line(protocol.encode_jsonl(command)) == command
    assert decode_host_command_line(b"   \n") is None
    assert decode_host_command_line(b"{broken") is None


def test_serialize_pixmaps_caps_and_filters() -> None:
    good = bytes([0xCC, 0x11, 0x22, 0x33]) * 4
    frames = serialize_pixmaps(
        [
            (2, 2, good),
            (0, 2, good),
            (2, 2, b"\x01\x02"),
            (tray_agent.MAX_PIXMAP_DIMENSION + 1, 1, b"\x00" * 4),
            "garbage",
        ]
    )
    assert len(frames) == 1
    assert frames[0].w == 2
    assert frames[0].h == 2
    assert base64.b64decode(frames[0].b64) == good
    oversized = bytes(tray_agent.TRAY_MAX_PIXMAP_BYTES + 16)
    assert serialize_pixmaps([(1, 1, oversized)]) == []

    large_icon = bytes([0x11, 0x22, 0x33, 0xFF]) * (512 * 512)
    large_frames = serialize_pixmaps([(512, 512, large_icon)])
    assert len(large_frames) == 1
    assert large_frames[0].w == 512
    assert large_frames[0].h == 512
    assert base64.b64decode(large_frames[0].b64) == large_icon


def test_guest_proc_info_defaults() -> None:
    info = GuestProcInfo(allowed=True, proc_info="app(1)", pid=1)
    assert info.instance_id == ""


# ------------------------------------------------------------------------------
# R4-2: Guest absolute IconName extension allowlist + process helper hardening
# ------------------------------------------------------------------------------


def test_r4_2_absolute_icon_name_extension_allowlist(tmp_path: Path) -> None:
    secret_key = tmp_path / "secret.key"
    secret_bytes = b"TOP-SECRET-PRIVATE-KEY-MATERIAL"
    secret_key.write_bytes(secret_bytes)
    extensionless = tmp_path / "id_ed25519"
    extensionless_bytes = b"ANOTHER-SECRET-WITHOUT-EXTENSION"
    extensionless.write_bytes(extensionless_bytes)
    empty_icon = tmp_path / "empty.png"
    empty_icon.write_bytes(b"")
    oversized = tmp_path / "huge.png"
    oversized.write_bytes(b"\x00" * (tray_agent.TRAY_MAX_ICON_BYTES + 1))

    agent = GuestTrayAgent(bus=None, emit=lambda ev: None)
    for index, candidate in enumerate(
        (secret_key, extensionless, empty_icon, oversized)
    ):
        props = _make_theme_props(tmp_path)
        props["IconThemePath"] = Variant("s", "")
        props["IconName"] = Variant("s", str(candidate))
        state = agent.build_state_for_props(f"bad-{index}", props, force_theme=True)
        assert state.ThemeFiles == {}
        rendered = repr(state)
        assert base64.b64encode(secret_bytes).decode("ascii") not in rendered
        assert base64.b64encode(extensionless_bytes).decode("ascii") not in rendered
        assert candidate.name not in (state.ThemeFiles or {})

    for extension in (".png", ".svg", ".xpm"):
        icon_path = tmp_path / f"abs-icon{extension}"
        icon_bytes = f"absolute-icon-bytes{extension}".encode()
        icon_path.write_bytes(icon_bytes)
        props = _make_theme_props(tmp_path)
        props["IconThemePath"] = Variant("s", "")
        props["IconName"] = Variant("s", str(icon_path))
        state = agent.build_state_for_props(
            f"good-{extension}",
            props,
            force_theme=True,
        )
        assert state.ThemeFiles == {
            icon_path.name: base64.b64encode(icon_bytes).decode("ascii")
        }
        assert state.IconName == icon_path.stem


def test_r4_2_proc_exe_suffix_stripping_and_watchdog_tokens() -> None:
    assert tray_agent.proc_exe_basename("/usr/bin/plasmashell (deleted)") == "plasmashell"
    assert (
        tray_agent.proc_exe_basename("/usr/bin/org_kde_powerdevil (deleted)")
        == "org_kde_powerdevil"
    )
    assert tray_agent.proc_exe_basename("/usr/bin/kded6") == "kded6"
    assert tray_agent.proc_exe_basename("/usr/bin/IBus (deleted)") == "ibus"

    tokens = tray_agent.QUIT_WATCHDOG_HELPER_TOKENS
    assert "guest wrapper" in tokens
    assert "guest daemon" in tokens
    assert "wayport-wrapper" in tokens
    assert "wayport-daemon" in tokens
    assert "waypipe" in tokens
    assert "wayport-tray-agent" in tokens
    assert "tray-agent" in tokens


# ------------------------------------------------------------------------------
# Bidirectional JSONL framing / integration over a private session bus
# ------------------------------------------------------------------------------


class FakeSniService(ServiceInterface):
    def __init__(self, theme_dir: Path) -> None:
        super().__init__("org.kde.StatusNotifierItem")
        self.theme_dir = str(theme_dir)
        self.activated: list[tuple[int, int]] = []
        self.other_calls: list[tuple[str, Any]] = []

    @dbus_property(access=PropertyAccess.READ)
    def Category(self) -> DBusStr:
        return "ApplicationStatus"

    @dbus_property(access=PropertyAccess.READ)
    def Id(self) -> DBusStr:
        return "fake-app"

    @dbus_property(access=PropertyAccess.READ)
    def Title(self) -> DBusStr:
        return "Fake App"

    @dbus_property(access=PropertyAccess.READ)
    def Status(self) -> DBusStr:
        return "Active"

    @dbus_property(access=PropertyAccess.READ)
    def WindowId(self) -> DBusInt32:
        return 0

    @dbus_property(access=PropertyAccess.READ)
    def IconName(self) -> DBusStr:
        return "fake-icon"

    @dbus_property(access=PropertyAccess.READ)
    def IconThemePath(self) -> DBusStr:
        return self.theme_dir

    @dbus_property(access=PropertyAccess.READ)
    def IconPixmap(self) -> DBusPixmapList:
        return [(2, 2, bytes([0xCC, 0x11, 0x22, 0x33]) * 4)]

    @dbus_property(access=PropertyAccess.READ)
    def OverlayIconName(self) -> DBusStr:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def OverlayIconPixmap(self) -> DBusPixmapList:
        return []

    @dbus_property(access=PropertyAccess.READ)
    def AttentionIconName(self) -> DBusStr:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def AttentionIconPixmap(self) -> DBusPixmapList:
        return []

    @dbus_property(access=PropertyAccess.READ)
    def AttentionMovieName(self) -> DBusStr:
        return ""

    @dbus_property(access=PropertyAccess.READ)
    def ToolTip(self) -> DBusToolTip:
        return ("fake-icon", [(1, 1, b"\x01\x02\x03\x04")], "Fake Tip", "Tooltip desc")

    @dbus_property(access=PropertyAccess.READ)
    def ItemIsMenu(self) -> DBusBool:
        return False

    @dbus_property(access=PropertyAccess.READ)
    def Menu(self) -> DBusObjectPath:
        return "/MenuBar"

    @method()
    def Activate(self, x: DBusInt32, y: DBusInt32) -> None:
        self.activated.append((int(x), int(y)))
        return None

    @method()
    def SecondaryActivate(self, x: DBusInt32, y: DBusInt32) -> None:
        self.other_calls.append(("SecondaryActivate", (int(x), int(y))))
        return None

    @method()
    def ContextMenu(self, x: DBusInt32, y: DBusInt32) -> None:
        self.other_calls.append(("ContextMenu", (int(x), int(y))))
        return None

    @method()
    def Scroll(self, delta: DBusInt32, orientation: DBusStr) -> None:
        self.other_calls.append(("Scroll", (int(delta), str(orientation))))
        return None

    @method()
    def ProvideXdgActivationToken(self, token: DBusStr) -> None:
        self.other_calls.append(("ProvideXdgActivationToken", str(token)))
        return None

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


class FakeDbusMenuService(ServiceInterface):
    def __init__(self) -> None:
        super().__init__("com.canonical.dbusmenu")
        self.events: list[tuple[int, str, str, Any, int]] = []
        self.layout_calls = 0
        self.about_to_show_calls: list[int] = []
        self.about_to_show_result = True

    @method()
    def GetLayout(
        self,
        parent_id: DBusInt32,
        recursion_depth: DBusInt32,
        property_names: DBusStrList,
    ) -> DBusMenuLayout:
        self.layout_calls += 1
        child_two = (2, {"label": Variant("s", "Open")}, [])
        child_one = (
            1,
            {
                "label": Variant("s", "_Quit"),
                "enabled": Variant("b", True),
                "count": Variant("u", 0xFFFFFFFF),
                "offset": Variant("x", -(2**63)),
                "big": Variant("t", 0xFFFFFFFFFFFFFFFF),
                "ratio": Variant("d", 1.5),
                "icon": Variant("ay", b"\x01\x02"),
                "children": Variant("aas", [["a", "b"]]),
            },
            [Variant("(ia{sv}av)", child_two)],
        )
        return (
            7,
            (
                0,
                {"children-display": Variant("s", "submenu")},
                [Variant("(ia{sv}av)", child_one)],
            ),
        )

    @method()
    def Event(
        self,
        item_id: DBusInt32,
        event_id: DBusStr,
        data: DBusVariant,
        timestamp: DBusUInt32,
    ) -> None:
        self.events.append(
            (int(item_id), str(event_id), str(data.signature), data.value, int(timestamp))
        )
        return None

    @method()
    def AboutToShow(self, item_id: DBusInt32) -> DBusBool:
        self.about_to_show_calls.append(int(item_id))
        return self.about_to_show_result


def _decoded_tray_events(lines: list[bytes]) -> list[protocol.TrayGuestEvent]:
    events: list[protocol.TrayGuestEvent] = []
    for raw in list(lines):
        decoded = protocol.try_decode_tray_line(raw)
        if decoded is not None:
            events.append(decoded)
    return events


async def test_bug9_stdio_bidirectional_jsonl_framing(dbus_address: str, tmp_path: Path) -> None:
    theme_dir = tmp_path / "theme"
    theme_dir.mkdir()
    (theme_dir / "fake-icon.png").write_bytes(b"\x89PNG-fake-icon")

    reader = asyncio.StreamReader()
    lines: list[bytes] = []
    channel = StreamWireChannel(reader, lines.append)
    stop_event = asyncio.Event()
    runner_task = asyncio.create_task(
        async_run_guest_tray_agent(
            stdio=True,
            channel=channel,
            bus_address=dbus_address,
            stop_event=stop_event,
            install_signal_handlers=False,
        )
    )
    client = await MessageBus(bus_address=dbus_address).connect()
    app_bus = await MessageBus(bus_address=dbus_address).connect()
    fake_sni = FakeSniService(theme_dir)
    fake_menu = FakeDbusMenuService()
    app_bus.export("/StatusNotifierItem", fake_sni)
    app_bus.export("/MenuBar", fake_menu)
    await app_bus.request_name("org.example.FakeSni")
    try:
        await _wait_service_owned(client, "org.kde.StatusNotifierWatcher")
        await _wait_service_owned(client, "org.freedesktop.Notifications")
        await _wait_service_owned(client, "org.freedesktop.ScreenSaver")

        register_reply = await client.call(
            Message(
                destination="org.kde.StatusNotifierWatcher",
                path="/StatusNotifierWatcher",
                interface="org.kde.StatusNotifierWatcher",
                member="RegisterStatusNotifierItem",
                signature="s",
                body=["org.example.FakeSni"],
            )
        )
        assert register_reply.message_type == MessageType.METHOD_RETURN

        await _wait_until(
            lambda: any(
                isinstance(ev, protocol.TrayItemAddedEvent)
                for ev in _decoded_tray_events(lines)
            ),
            message="item_added tray event",
        )
        added = next(
            ev
            for ev in _decoded_tray_events(lines)
            if isinstance(ev, protocol.TrayItemAddedEvent)
        )
        key = added.key
        assert key == f"{app_bus.unique_name}/StatusNotifierItem"
        assert added.state.Id == "fake-app"
        assert added.state.Title == "Fake App"
        assert added.state.IconName == "fake-icon"
        assert added.state.MenuPath == "/MenuBar"
        assert added.state.ThemeFiles == {
            "fake-icon.png": base64.b64encode(b"\x89PNG-fake-icon").decode("ascii")
        }
        assert len(added.state.IconPixmap) == 1
        assert added.state.IconPixmap[0].w == 2
        assert added.state.IconPixmap[0].h == 2
        assert base64.b64decode(added.state.IconPixmap[0].b64) == (
            bytes([0xCC, 0x11, 0x22, 0x33]) * 4
        )
        assert added.state.ToolTip.icon_name == "fake-icon"
        assert added.state.ToolTip.title == "Fake Tip"
        assert added.menu is not None
        assert added.menu.revision == 7
        assert added.menu.root.props["children-display"] == protocol.DbusVariantWire(
            t="s",
            v="submenu",
        )
        child = added.menu.root.children[0]
        assert child.id == 1
        assert child.props["label"] == protocol.DbusVariantWire(t="s", v="_Quit")
        assert child.props["enabled"] == protocol.DbusVariantWire(t="b", v=True)
        assert child.props["count"] == protocol.DbusVariantWire(t="u", v=0xFFFFFFFF)
        assert child.props["offset"] == protocol.DbusVariantWire(t="x", v=-(2**63))
        assert child.props["big"] == protocol.DbusVariantWire(
            t="t",
            v=0xFFFFFFFFFFFFFFFF,
        )
        assert child.props["ratio"] == protocol.DbusVariantWire(t="d", v=1.5)
        assert child.props["icon"] == protocol.DbusVariantWire(
            t="ay",
            v=base64.b64encode(b"\x01\x02").decode("ascii"),
        )
        assert child.props["children"] == protocol.DbusVariantWire(
            t="aas",
            v=[["a", "b"]],
        )
        assert child.children[0].id == 2

        fake_sni.NewIcon()
        await _wait_until(
            lambda: any(
                isinstance(ev, protocol.TrayItemUpdatedEvent) and ev.key == key
                for ev in _decoded_tray_events(lines)
            ),
            message="item_updated tray event after NewIcon",
        )
        updated = next(
            ev
            for ev in reversed(_decoded_tray_events(lines))
            if isinstance(ev, protocol.TrayItemUpdatedEvent) and ev.key == key
        )
        assert updated.state.ThemeFiles is None
        assert len(updated.state.IconPixmap) == 1

        info_reply = await client.call(
            Message(
                destination="org.freedesktop.Notifications",
                path="/org/freedesktop/Notifications",
                interface="org.freedesktop.Notifications",
                member="GetServerInformation",
            )
        )
        assert info_reply.body == ["wayport", "wayport", __version__, "1.2"]
        cap_reply = await client.call(
            Message(
                destination="org.freedesktop.Notifications",
                path="/org/freedesktop/Notifications",
                interface="org.freedesktop.Notifications",
                member="GetCapabilities",
            )
        )
        assert cap_reply.body == [["body", "body-markup"]]

        notify_msg = dict(
            destination="org.freedesktop.Notifications",
            path="/org/freedesktop/Notifications",
            interface="org.freedesktop.Notifications",
            member="Notify",
            signature="susssasa{sv}i",
        )
        first_reply = await client.call(
            Message(**notify_msg, body=["App", 0, "icon", "Hello", "Body", [], {}, -1])
        )
        second_reply = await client.call(
            Message(**notify_msg, body=["App", 0, "icon", "Hello 2", "Body", [], {}, 2000])
        )
        third_reply = await client.call(
            Message(**notify_msg, body=["App", 1, "icon", "Replaced", "Body", [], {}, -1])
        )
        assert first_reply.body == [1]
        assert second_reply.body == [2]
        assert third_reply.body == [1]
        await _wait_until(
            lambda: sum(
                isinstance(ev, protocol.NotificationWireEvent)
                for ev in _decoded_tray_events(lines)
            )
            >= 3,
            message="three notify tray events",
        )
        notifications = [
            ev
            for ev in _decoded_tray_events(lines)
            if isinstance(ev, protocol.NotificationWireEvent)
        ]
        assert notifications[0].id == 1
        assert notifications[0].replaces_id == 0
        assert notifications[0].app_name == "App"
        assert notifications[0].summary == "Hello"
        assert notifications[0].timeout == -1
        assert notifications[1].id == 2
        assert notifications[1].replaces_id == 0
        assert notifications[1].timeout == 2000
        assert notifications[2].id == 1
        assert notifications[2].replaces_id == 1
        assert notifications[2].summary == "Replaced"

        commands = [
            protocol.MenuEventCmd(key=key, menu_id=1, event_id="opened", timestamp=10),
            protocol.MenuEventCmd(key=key, menu_id=1, event_id="clicked", timestamp=11),
            protocol.MenuEventCmd(key=key, menu_id=1, event_id="closed", timestamp=12),
            protocol.ActivateCmd(key=key, x=7, y=8),
            protocol.AboutToShowCmd(key=key, menu_id=0),
        ]
        for command in commands:
            reader.feed_data(protocol.encode_jsonl(command))

        def _commands_recorded() -> bool:
            return (
                len(fake_menu.events) >= 3
                and fake_sni.activated == [(7, 8)]
                and fake_menu.about_to_show_calls == [0]
                and any(
                    isinstance(ev, protocol.TrayMenuUpdatedEvent) and ev.key == key
                    for ev in _decoded_tray_events(lines)
                )
            )

        await _wait_until(_commands_recorded, message="host commands forwarded to guest app")
        event_records = fake_menu.events[:3]
        assert [(e[0], e[1], e[2], e[3], e[4]) for e in event_records] == [
            (1, "opened", "i", 0, 10),
            (1, "clicked", "i", 0, 11),
            (1, "closed", "i", 0, 12),
        ]
        assert fake_menu.layout_calls >= 3

        app_bus.disconnect()
        await _wait_until(
            lambda: any(
                isinstance(ev, protocol.TrayItemRemovedEvent) and ev.key == key
                for ev in _decoded_tray_events(lines)
            ),
            message="item_removed tray event after guest app exit",
        )

        reader.feed_eof()
        rc = await asyncio.wait_for(runner_task, timeout=3.0)
        assert rc == 0
    finally:
        if not runner_task.done():
            stop_event.set()
            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await runner_task
        with contextlib.suppress(Exception):
            app_bus.disconnect()
        with contextlib.suppress(Exception):
            client.disconnect()


async def test_bug9_vsock_hybrid_stdin_eof_monitor_disabled_vs_enabled(
    dbus_address: str,
) -> None:
    client = await MessageBus(bus_address=dbus_address).connect()
    try:
        # Case 1: /dev/null-style stdin is NOT a lifecycle channel; vsock EOF ends the agent.
        channel_reader = asyncio.StreamReader()
        channel = StreamWireChannel(channel_reader, lambda data: None)
        stdin_reader = asyncio.StreamReader()
        stop_event = asyncio.Event()
        runner_task = asyncio.create_task(
            async_run_guest_tray_agent(
                vsock_port=5555,
                channel=channel,
                bus_address=dbus_address,
                stop_event=stop_event,
                install_signal_handlers=False,
                monitor_stdin_eof=False,
                stdin_eof_reader=stdin_reader,
            )
        )
        try:
            await _wait_service_owned(client, "org.kde.StatusNotifierWatcher", timeout=3.0)
            stdin_reader.feed_eof()
            await asyncio.sleep(0.05)
            assert not runner_task.done()
            channel_reader.feed_eof()
            rc = await asyncio.wait_for(runner_task, timeout=2.0)
            assert rc == 0
        finally:
            if not runner_task.done():
                stop_event.set()
                runner_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await runner_task

        # Case 2: pipe/socket stdin EOF (hybrid SSH) exits immediately while channel stays open.
        await _wait_service_released(client, "org.kde.StatusNotifierWatcher")
        channel_reader_two = asyncio.StreamReader()
        channel_two = StreamWireChannel(channel_reader_two, lambda data: None)
        stdin_reader_two = asyncio.StreamReader()
        stop_event_two = asyncio.Event()
        runner_task_two = asyncio.create_task(
            async_run_guest_tray_agent(
                vsock_port=5556,
                channel=channel_two,
                bus_address=dbus_address,
                stop_event=stop_event_two,
                install_signal_handlers=False,
                monitor_stdin_eof=True,
                stdin_eof_reader=stdin_reader_two,
            )
        )
        try:
            await _wait_service_owned(client, "org.kde.StatusNotifierWatcher", timeout=3.0)
            started = time.monotonic()
            stdin_reader_two.feed_eof()
            rc = await asyncio.wait_for(runner_task_two, timeout=2.0)
            assert rc == 0
            assert time.monotonic() - started < 1.0
        finally:
            if not runner_task_two.done():
                stop_event_two.set()
                runner_task_two.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await runner_task_two
    finally:
        with contextlib.suppress(Exception):
            client.disconnect()


async def test_guest_agent_name_owner_changed_removes_items_immediately() -> None:
    events: list[protocol.TrayGuestEvent] = []
    agent = GuestTrayAgent(bus=None, emit=events.append)
    agent.items[":1.9/StatusNotifierItem"] = tray_agent.TrayItem(
        key=":1.9/StatusNotifierItem",
        bus_name="org.example.App",
        owner=":1.9",
        obj_path="/StatusNotifierItem",
        sni_interface=tray_agent.SNI_IFACE,
        menu_path="",
        pid=123,
        instance_id="",
    )
    agent.registered_items[":1.9/StatusNotifierItem"] = ":1.9"

    message = Message.new_signal(
        path="/org/freedesktop/DBus",
        interface="org.freedesktop.DBus",
        member="NameOwnerChanged",
        signature="sss",
        body=["org.example.App", ":1.9", ""],
    )
    agent._on_bus_message(message)
    # No running loop yet: schedule happened via get_running_loop; drain manually.
    await agent.drain_tasks()

    assert ":1.9/StatusNotifierItem" not in agent.items
    assert ":1.9/StatusNotifierItem" not in agent.registered_items
    assert events == [protocol.TrayItemRemovedEvent(key=":1.9/StatusNotifierItem")]


def test_guest_agent_wire_identifiers() -> None:
    assert tray_agent.SNW_OBJ_PATH == "/StatusNotifierWatcher"
    assert tray_agent.NOTIF_OBJ_PATH == "/org/freedesktop/Notifications"
    assert tray_agent.SCREENSAVER_PATHS == ("/ScreenSaver", "/org/freedesktop/ScreenSaver")
    assert tray_agent.SNW_BUS_NAME == "org.kde.StatusNotifierWatcher"
    assert tray_agent.SNW_BUS_NAME_FDO == "org.freedesktop.StatusNotifierWatcher"
    assert os.path.exists(os.devnull)
