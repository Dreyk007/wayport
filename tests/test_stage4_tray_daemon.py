# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 4 tests for the async dbus-fast + Pillow host tray daemon."""

import asyncio
import base64
import contextlib
import dataclasses
import io
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from dbus_fast import (
    Message,
    MessageType,
    Variant,
)
from dbus_fast.aio import MessageBus
from PIL import Image

from wayport import protocol
from wayport.config import (
    HostPaths,
    RuntimeConfig,
    build_runtime_config,
    resolve_host_paths,
)
from wayport.constants import TRAY_MAX_ICON_BYTES, TRAY_MAX_PIXMAP_BYTES
from wayport.host.tray_daemon import (
    HostDbusMenuInterface,
    HostSNIInterface,
    HostTrayBridge,
    IconCacheManager,
    _format_remote_ssh_command,
    decode_guest_event_line,
    pack_pixmap_frames,
    rasterize_icon_to_argb32,
    sync_theme_files_safe,
)


def make_cfg_and_paths(
    tmp_path: Path,
    *,
    mode: str = "ssh",
    target: str = "user@vm",
    cid: int | None = None,
) -> tuple[RuntimeConfig, HostPaths]:
    env = {
        "HOME": str(tmp_path),
        "XDG_RUNTIME_DIR": str(tmp_path / "run"),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
    }
    cfg = build_runtime_config(
        mode=mode,
        vm_target=target,
        vsock_cid=cid,
        require_target=True,
        env=env,
    )
    paths = resolve_host_paths(env=env, home=tmp_path)
    return cfg, paths


def make_state(**overrides: Any) -> protocol.TrayItemStateWire:
    defaults: dict[str, Any] = {
        "Category": "ApplicationStatus",
        "Id": "demo-app",
        "Title": "Demo App",
        "Status": "Active",
        "WindowId": 0,
        "IconName": "",
        "IconPixmap": [],
        "OverlayIconName": "",
        "OverlayIconPixmap": [],
        "AttentionIconName": "",
        "AttentionIconPixmap": [],
        "AttentionMovieName": "",
        "ToolTip": protocol.ToolTipWire(),
        "ItemIsMenu": False,
        "MenuPath": "",
        "ThemeFiles": None,
    }
    defaults.update(overrides)
    return protocol.TrayItemStateWire(**defaults)


def make_png_bytes(
    color: tuple[int, int, int, int] = (0x11, 0x22, 0x33, 0xCC),
    size: tuple[int, int] = (4, 4),
) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


async def _wait_until(predicate: Any, timeout: float = 3.0, message: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {message}")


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


# ------------------------------------------------------------------------------
# Pillow ARGB32 rasterization (PERF-4)
# ------------------------------------------------------------------------------


def test_rasterize_icon_to_argb32_exact_bytes(tmp_path: Path) -> None:
    icon_path = tmp_path / "icon.png"
    Image.new("RGBA", (4, 4), (0x11, 0x22, 0x33, 0xCC)).save(
        icon_path,
        format="PNG",
    )
    result = rasterize_icon_to_argb32(icon_path, size=48)
    assert result is not None
    width, height, data = result
    assert (width, height) == (4, 4)
    assert data == b"\xcc\x11\x22\x33" * 16


def test_rasterize_icon_to_argb32_resizes_and_rejects_invalid(tmp_path: Path) -> None:
    big_path = tmp_path / "big.png"
    Image.new("RGBA", (96, 64), (0x11, 0x22, 0x33, 0xCC)).save(
        big_path,
        format="PNG",
    )
    resized = rasterize_icon_to_argb32(big_path, size=48)
    assert resized is not None
    width, height, data = resized
    assert 0 < width <= 48
    assert 0 < height <= 48
    assert len(data) == width * height * 4

    assert rasterize_icon_to_argb32(tmp_path / "missing.png") is None
    bad_path = tmp_path / "bad.png"
    bad_path.write_bytes(b"not a real image")
    assert rasterize_icon_to_argb32(bad_path) is None


def test_pack_pixmap_frames_accepts_large_pixmaps_and_rejects_oversize() -> None:
    raw_512 = bytes([0x10, 0x20, 0x30, 0xFF]) * (512 * 512)
    frames = [
        protocol.PixmapFrame(
            w=512,
            h=512,
            b64=base64.b64encode(raw_512).decode("ascii"),
        ),
    ]
    assert pack_pixmap_frames(frames) == [(512, 512, raw_512)]

    oversize_dim = protocol.PixmapFrame(
        w=2048,
        h=1,
        b64=base64.b64encode(b"\x00" * (2048 * 4)).decode("ascii"),
    )
    assert pack_pixmap_frames([oversize_dim]) == []

    oversize_payload = protocol.PixmapFrame(
        w=1,
        h=1,
        b64=base64.b64encode(b"\x00" * (TRAY_MAX_PIXMAP_BYTES + 16)).decode("ascii"),
    )
    assert pack_pixmap_frames([oversize_payload]) == []


# ------------------------------------------------------------------------------
# sync_theme_files_safe path traversal / symlink / size protections
# ------------------------------------------------------------------------------


def test_sync_theme_files_safe_blocks_traversal_symlinks_and_oversize(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_target = outside_dir / "target.png"
    (dest / "escape.png").symlink_to(outside_target)
    (dest / "linkdir").symlink_to(outside_dir)

    payload = base64.b64encode(b"valid-icon-bytes").decode("ascii")
    oversized = base64.b64encode(b"\x00" * (TRAY_MAX_ICON_BYTES + 1)).decode("ascii")
    abs_evil = tmp_path / "abs-evil.png"
    theme_files = {
        "../evil.png": payload,
        str(abs_evil): payload,
        "escape.png": payload,
        "linkdir/evil.png": payload,
        "oversized.png": oversized,
        "script.sh": payload,
        "": payload,
        "nested/valid.png": payload,
        "palette.theme": payload,
    }
    sync_theme_files_safe(dest, theme_files)

    assert (dest / "nested" / "valid.png").read_bytes() == b"valid-icon-bytes"
    assert (dest / "palette.theme").read_bytes() == b"valid-icon-bytes"
    assert not abs_evil.exists()
    assert not outside_target.exists()
    assert not (outside_dir / "evil.png").exists()
    assert (dest / "escape.png").is_symlink()
    assert (dest / "linkdir").is_symlink()
    assert not (dest / "oversized.png").exists()
    assert not (dest / "script.sh").exists()
    assert not (tmp_path / "evil.png").exists()


def test_preserve_synced_theme_files_when_theme_files_none_arrives(
    tmp_path: Path,
) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path)
    icon_cache = IconCacheManager(cfg, paths)
    commands: list[protocol.TrayHostCommand] = []
    png = make_png_bytes()
    key = ":1.5/StatusNotifierItem"
    initial = make_state(
        IconName="demo-icon",
        IconPixmap=[],
        ThemeFiles={"demo-icon.png": base64.b64encode(png).decode("ascii")},
    )
    sni = HostSNIInterface(
        key,
        initial,
        send_command=commands.append,
        icon_cache=icon_cache,
        vm_label=cfg.vm_label,
    )
    theme_dir = Path(sni.host_theme_dir)
    assert theme_dir.is_dir()
    assert (theme_dir / "demo-icon.png").read_bytes() == png
    assert sni.IconPixmap == [(4, 4, b"\xcc\x11\x22\x33" * 16)]

    updated = make_state(IconName="demo-icon", IconPixmap=[], ThemeFiles=None)
    sni.apply_state(updated, emit_signals=True)
    assert sni.host_theme_dir == str(theme_dir)
    assert (theme_dir / "demo-icon.png").read_bytes() == png
    assert sni.IconPixmap == [(4, 4, b"\xcc\x11\x22\x33" * 16)]
    assert commands == []
    assert sni.Title == "Demo App [vm]"


def test_title_and_tooltip_badging_avoids_double_badge(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, target="user@work-vm")
    icon_cache = IconCacheManager(cfg, paths)
    state = make_state(
        Title="My App_status_icon_42",
        ToolTip=protocol.ToolTipWire(title="Tip_status_icon_1", desc="desc"),
    )
    sni = HostSNIInterface(
        "k1",
        state,
        send_command=lambda cmd: None,
        icon_cache=icon_cache,
        vm_label=cfg.vm_label,
    )
    assert sni.Title == "My App [work-vm]"
    assert sni.ToolTip[2] == "Tip [work-vm]"
    assert sni.ToolTip[3] == "desc"

    already_badged = make_state(
        Title="My App [WORK-VM]",
        ToolTip=protocol.ToolTipWire(title="Tip [work-vm]"),
    )
    sni_two = HostSNIInterface(
        "k2",
        already_badged,
        send_command=lambda cmd: None,
        icon_cache=icon_cache,
        vm_label=cfg.vm_label,
    )
    assert sni_two.Title == "My App [WORK-VM]"
    assert sni_two.ToolTip[2] == "Tip [work-vm]"


# ------------------------------------------------------------------------------
# BUG-9 host notification replaces_id mapping
# ------------------------------------------------------------------------------


class _FakeHostBus:
    def __init__(self, next_id: int = 42) -> None:
        self.messages: list[Message] = []
        self.next_id = next_id

    async def call(self, message: Message) -> Any:
        self.messages.append(message)
        if message.member == "Notify":
            return SimpleNamespace(
                message_type=MessageType.METHOD_RETURN,
                body=[self.next_id],
                signature="u",
            )
        return SimpleNamespace(message_type=MessageType.METHOD_RETURN, body=[])


async def test_bug9_notification_replaces_id_mapping(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, target="user@vm")
    fake_bus = _FakeHostBus(next_id=42)
    bridge = HostTrayBridge(cfg, paths=paths, host_bus=fake_bus)

    first = protocol.NotificationWireEvent(
        id=1,
        replaces_id=0,
        app_name="Firefox",
        app_icon="firefox",
        summary="Download complete",
        body="file.iso",
        timeout=5000,
    )
    await bridge.forward_notification(first)

    assert len(fake_bus.messages) == 1
    message = fake_bus.messages[0]
    assert message.destination == "org.freedesktop.Notifications"
    assert message.path == "/org/freedesktop/Notifications"
    assert message.member == "Notify"
    assert message.signature == "susssasa{sv}i"
    assert message.body[0] == "Firefox [vm]"
    assert message.body[1] == 0
    assert message.body[2] == "firefox"
    assert message.body[3] == "Download complete"
    assert message.body[4] == "file.iso"
    assert message.body[5] == []
    assert message.body[6] == {}
    assert message.body[7] == 5000
    assert bridge.notif_map[1] == 42

    second = protocol.NotificationWireEvent(
        id=1,
        replaces_id=1,
        app_name="Firefox",
        app_icon="firefox",
        summary="Download complete (updated)",
        body="file.iso",
        timeout=5000,
    )
    await bridge.forward_notification(second)
    assert len(fake_bus.messages) == 2
    assert fake_bus.messages[1].body[1] == 42
    assert bridge.notif_map[1] == 42

    third = protocol.NotificationWireEvent(id=2, replaces_id=999)
    await bridge.forward_notification(third)
    assert fake_bus.messages[2].body[0] == "Wayport [vm]"
    assert fake_bus.messages[2].body[1] == 0
    assert bridge.notif_map[2] == 42

    for guest_id in range(3, 3 + 300):
        await bridge.forward_notification(protocol.NotificationWireEvent(id=guest_id))
    assert len(bridge.notif_map) == 256
    assert 1 not in bridge.notif_map
    assert 2 not in bridge.notif_map
    assert bridge.notif_map[3 + 299] == 42


# ------------------------------------------------------------------------------
# BUG-9 stale tray-icon cache pruning
# ------------------------------------------------------------------------------


def test_bug9_icon_cache_prunes_dead_pid_and_keeps_live_entries(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="hybrid", target="user@vm", cid=3)
    paths.tray_icons_dir.mkdir(parents=True, exist_ok=True)
    dead_dir = paths.tray_icons_dir / "vm-abc-99999999"
    dead_dir.mkdir()
    live_dir = paths.tray_icons_dir / f"{cfg.target_cache_key}-{os.getpid()}"
    live_dir.mkdir()
    (live_dir / "keep.png").write_bytes(b"keep")

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    child_dir = paths.tray_icons_dir / f"vm-abc-{child.pid}"
    child_dir.mkdir()
    try:
        manager = IconCacheManager(cfg, paths)
        manager.prune_stale_instances()
        assert not dead_dir.exists()
        assert live_dir.exists()
        assert (live_dir / "keep.png").read_bytes() == b"keep"
        assert child_dir.exists()

        manager.ensure_instance_root()
        assert manager.instance_root == live_dir
        manager.cleanup()
        assert not live_dir.exists()
        assert child_dir.exists()
    finally:
        child.terminate()
        child.wait(timeout=2)


# ------------------------------------------------------------------------------
# SEC-1 & BUG-9 lifecycle test (rogue CID rejection + deterministic shutdown)
# ------------------------------------------------------------------------------


class _FakeTransport:
    def __init__(self, cid: int = 3, remote_cmd: list[str] | None = None) -> None:
        self.cid = cid
        self.remote_cmd = remote_cmd if remote_cmd is not None else ["wayport"]

    def ensure_guest_ready(self) -> None:
        return None

    def resolve_expected_vsock_cid(self) -> int:
        return self.cid

    def remote_wayport_command(self) -> list[str]:
        return list(self.remote_cmd)


class _FakeListener:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[Any, int]] = asyncio.Queue()
        self.closed = False

    async def accept(self) -> tuple[Any, int]:
        return await self.queue.get()

    def close(self) -> None:
        self.closed = True


async def test_sec1_and_bug9_lifecycle_ipc_and_shutdown(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="hybrid", target="user@vm", cid=3)
    paths.tray_icons_dir.mkdir(parents=True, exist_ok=True)
    dead_dir = paths.tray_icons_dir / "vm-abc-99999999"
    dead_dir.mkdir()
    live_dir = paths.tray_icons_dir / f"{cfg.target_cache_key}-{os.getpid()}"
    live_dir.mkdir(parents=True, exist_ok=True)
    marker = live_dir / "marker.txt"
    marker.write_text("live", encoding="utf-8")

    listener = _FakeListener()
    spawned: list[asyncio.subprocess.Process] = []

    async def fake_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        spawned.append(proc)
        return proc

    bridge = HostTrayBridge(
        cfg,
        paths=paths,
        transport=_FakeTransport(3),
        icon_cache=IconCacheManager(cfg, paths),
        listener_factory=lambda port: listener,
        spawn_process=fake_spawn,
        build_ssh_cmd_fn=lambda cfg_arg: ["ssh", "user@vm"],
        accept_timeout=5.0,
        reconnect_delay=0.05,
    )
    run_task = asyncio.create_task(bridge.run())
    rogue_a, rogue_b = socket.socketpair()
    good_a, good_b = socket.socketpair()
    try:
        await _wait_until(
            lambda: len(spawned) == 1 and not dead_dir.exists(),
            message="daemon startup and dead cache pruning",
        )
        assert live_dir.exists()
        assert marker.read_text(encoding="utf-8") == "live"

        listener.queue.put_nowait((rogue_a, 99))
        await _wait_until(
            lambda: rogue_a.fileno() == -1,
            message="rogue AF_VSOCK peer rejection",
        )
        rogue_b.settimeout(1.0)
        assert rogue_b.recv(1) == b""

        listener.queue.put_nowait((good_a, 3))
        await _wait_until(
            lambda: bridge.session_active,
            message="verified AF_VSOCK tray session",
        )

        started = time.monotonic()
        bridge.stop_event.set()
        rc = await asyncio.wait_for(run_task, timeout=2.0)
        elapsed = time.monotonic() - started
        assert rc == 0
        assert elapsed < 2.0
        assert spawned[0].returncode is not None
        assert good_a.fileno() == -1
        assert listener.closed
        assert not live_dir.exists()
        assert not marker.exists()
    finally:
        if not run_task.done():
            bridge.stop_event.set()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await run_task
        for sock in (rogue_a, rogue_b, good_a, good_b):
            with contextlib.suppress(OSError):
                sock.close()


async def test_bug9_accept_timeout_terminates_child_on_stop(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="hybrid", target="user@vm", cid=3)
    listener = _FakeListener()
    spawned: list[asyncio.subprocess.Process] = []

    async def fake_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        spawned.append(proc)
        return proc

    bridge = HostTrayBridge(
        cfg,
        paths=paths,
        transport=_FakeTransport(3),
        icon_cache=IconCacheManager(cfg, paths),
        listener_factory=lambda port: listener,
        spawn_process=fake_spawn,
        build_ssh_cmd_fn=lambda cfg_arg: ["ssh", "user@vm"],
        accept_timeout=30.0,
        reconnect_delay=0.05,
    )
    run_task = asyncio.create_task(bridge.run())
    try:
        await _wait_until(lambda: len(spawned) == 1, message="ssh child spawn")
        started = time.monotonic()
        bridge.stop_event.set()
        rc = await asyncio.wait_for(run_task, timeout=2.0)
        assert rc == 0
        assert time.monotonic() - started < 2.0
        assert spawned[0].returncode is not None
        assert listener.closed
    finally:
        if not run_task.done():
            bridge.stop_event.set()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await run_task


class _DynamicCidTransport:
    def __init__(self) -> None:
        self._ping_cache: Any = SimpleNamespace(vsock_cid=99)
        self.ping_cache_was_cleared: list[bool] = []
        self.resolve_calls = 0
        self.outcomes: list[Any] = [RuntimeError("VM offline"), 3, 4]

    def ensure_guest_ready(self) -> None:
        return None

    def remote_wayport_command(self) -> list[str]:
        return ["wayport"]

    def resolve_expected_vsock_cid(self) -> int:
        self.ping_cache_was_cleared.append(self._ping_cache is None)
        index = min(self.resolve_calls, len(self.outcomes) - 1)
        self.resolve_calls += 1
        outcome = self.outcomes[index]
        if isinstance(outcome, Exception):
            raise outcome
        self._ping_cache = SimpleNamespace(vsock_cid=int(outcome))
        return int(outcome)


async def test_r4_1_hybrid_re_resolves_dynamic_cid_across_reconnects(
    tmp_path: Path,
) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="hybrid", target="user@vm", cid=None)
    assert cfg.vsock_cid is None
    transport = _DynamicCidTransport()
    listener = _FakeListener()
    spawned: list[asyncio.subprocess.Process] = []

    async def fake_spawn(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        spawned.append(proc)
        return proc

    bridge = HostTrayBridge(
        cfg,
        paths=paths,
        transport=transport,
        icon_cache=IconCacheManager(cfg, paths),
        listener_factory=lambda port: listener,
        spawn_process=fake_spawn,
        build_ssh_cmd_fn=lambda cfg_arg: ["ssh", "user@vm"],
        accept_timeout=5.0,
        reconnect_delay=0.02,
    )
    run_task = asyncio.create_task(bridge.run())
    session_one_guest: socket.socket | None = None
    stale_a: socket.socket | None = None
    stale_b: socket.socket | None = None
    good_a: socket.socket | None = None
    good_b: socket.socket | None = None
    try:
        # Attempt 1 raises "VM offline"; the daemon must stay alive and retry.
        await _wait_until(
            lambda: transport.resolve_calls >= 2,
            timeout=2.0,
            message="hybrid CID re-resolution retry after VM offline",
        )
        assert not run_task.done()
        assert bridge.exit_code == 0

        # Attempt 2: VM boots with CID 3 -> accepted session.
        session_one_guest, host_side_one = socket.socketpair()
        listener.queue.put_nowait((host_side_one, 3))
        await _wait_until(
            lambda: bridge.session_active and len(spawned) == 1,
            timeout=2.0,
            message="session with CID 3",
        )
        session_one_guest.close()
        session_one_guest = None
        await _wait_until(
            lambda: not bridge.session_active,
            timeout=2.0,
            message="first session teardown",
        )

        # Attempt 3: VM reboots with dynamic CID 4 -> reject stale 3, accept 4.
        await _wait_until(
            lambda: transport.resolve_calls >= 3 and len(spawned) == 2,
            timeout=2.0,
            message="CID re-resolution to 4 after VM reboot",
        )
        stale_a, stale_b = socket.socketpair()
        listener.queue.put_nowait((stale_a, 3))
        await _wait_until(
            lambda: stale_a.fileno() == -1,
            timeout=2.0,
            message="stale CID 3 rejection after VM reboot",
        )
        stale_b.settimeout(1.0)
        assert stale_b.recv(1) == b""

        good_a, good_b = socket.socketpair()
        listener.queue.put_nowait((good_a, 4))
        await _wait_until(
            lambda: bridge.session_active,
            timeout=2.0,
            message="session with new dynamic CID 4",
        )

        assert transport.resolve_calls == 3
        assert transport.ping_cache_was_cleared == [True, True, True]

        bridge.stop_event.set()
        rc = await asyncio.wait_for(run_task, timeout=2.0)
        assert rc == 0
        assert bridge.exit_code == 0
        assert len(spawned) == 2
        assert all(proc.returncode is not None for proc in spawned)
        assert listener.closed
    finally:
        if not run_task.done():
            bridge.stop_event.set()
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await run_task
        for sock in (session_one_guest, stale_a, stale_b, good_a, good_b):
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()


async def test_r4_1_pure_vsock_mode_without_cid_fails_fast(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="vsock", target="vsock://3")
    assert cfg.vsock_cid == 3
    cfg_without_cid = dataclasses.replace(cfg, vsock_cid=None)
    listener_factory_calls: list[int] = []

    def listener_factory(port: int) -> Any:
        listener_factory_calls.append(port)
        return _FakeListener()

    bridge = HostTrayBridge(
        cfg_without_cid,
        paths=paths,
        transport=_FakeTransport(3),
        icon_cache=IconCacheManager(cfg_without_cid, paths),
        listener_factory=listener_factory,
        build_ssh_cmd_fn=lambda cfg_arg: ["ssh", "user@vm"],
    )
    rc = await bridge.run()
    assert rc == 1
    assert bridge.exit_code == 1
    assert listener_factory_calls == []


# ------------------------------------------------------------------------------
# R4-3: safe remote shell command formatting for SSH invocations
# ------------------------------------------------------------------------------


def test_r4_3_format_remote_ssh_command_quoting() -> None:
    assert (
        _format_remote_ssh_command(
            ['"$HOME"/.local/bin/wayport'],
            ["guest", "tray-agent", "--vsock", "5001"],
        )
        == '"$HOME"/.local/bin/wayport guest tray-agent --vsock 5001'
    )
    assert (
        _format_remote_ssh_command(
            ["/opt/my wayport/wayport"],
            ["guest", "tray-agent", "--stdio"],
        )
        == "'/opt/my wayport/wayport' guest tray-agent --stdio"
    )
    assert (
        _format_remote_ssh_command(
            ["'/opt/my wayport/wayport'"],
            ["guest", "tray-agent", "--stdio"],
        )
        == "'/opt/my wayport/wayport' guest tray-agent --stdio"
    )
    assert (
        _format_remote_ssh_command(
            ['"$HOME"/custom wayport/wayport'],
            ["guest", "tray-agent", "arg with spaces", "--debug"],
        )
        == '"$HOME"/custom wayport/wayport guest tray-agent \'arg with spaces\' --debug'
    )


async def test_r4_3_ssh_invocations_pass_single_remote_command_argument(
    tmp_path: Path,
) -> None:
    captured: list[list[str]] = []

    async def fake_spawn(*args: Any, **kwargs: Any) -> Any:
        captured.append([str(arg) for arg in args])
        return SimpleNamespace(stdin=None, stdout=None, stderr=None)

    ssh_cfg, ssh_paths = make_cfg_and_paths(
        tmp_path / "ssh",
        mode="ssh",
        target="user@vm",
    )
    ssh_bridge = HostTrayBridge(
        ssh_cfg,
        paths=ssh_paths,
        transport=_FakeTransport(3, ['"$HOME"/.local/bin/wayport']),
        icon_cache=IconCacheManager(ssh_cfg, ssh_paths),
        spawn_process=fake_spawn,
        build_ssh_cmd_fn=lambda cfg_arg: ["ssh", "-o", "BatchMode=yes", "user@vm"],
    )
    await ssh_bridge._start_ssh_agent()
    ssh_argv = captured[-1]
    assert ssh_argv[:-1] == ["ssh", "-o", "BatchMode=yes", "user@vm"]
    assert ssh_argv[-1] == '"$HOME"/.local/bin/wayport guest tray-agent --stdio'

    hybrid_cfg, hybrid_paths = make_cfg_and_paths(
        tmp_path / "hybrid",
        mode="hybrid",
        target="user@vm",
        cid=3,
    )
    hybrid_bridge = HostTrayBridge(
        hybrid_cfg,
        paths=hybrid_paths,
        transport=_FakeTransport(3, ["/opt/my wayport/wayport"]),
        icon_cache=IconCacheManager(hybrid_cfg, hybrid_paths),
        spawn_process=fake_spawn,
        build_ssh_cmd_fn=lambda cfg_arg: ["ssh", "-o", "BatchMode=yes", "user@vm"],
    )
    await hybrid_bridge._start_guest_trigger()
    hybrid_argv = captured[-1]
    assert hybrid_argv[:-1] == ["ssh", "-o", "BatchMode=yes", "user@vm"]
    assert (
        hybrid_argv[-1]
        == "'/opt/my wayport/wayport' guest tray-agent --vsock 5001"
    )

    for bridge in (ssh_bridge, hybrid_bridge):
        tasks = list(bridge._tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


# ------------------------------------------------------------------------------
# HostTrayBridge item lifecycle with an injected item bus
# ------------------------------------------------------------------------------


class _FakeItemBus:
    def __init__(self) -> None:
        self.exported: dict[str, Any] = {}
        self.names: list[str] = []
        self.calls: list[Message] = []
        self.disconnected = False

    async def request_name(self, name: str, flags: Any = None) -> Any:
        self.names.append(name)
        return None

    def export(self, path: str, interface: Any) -> None:
        self.exported[path] = interface

    def unexport(self, path: str, interface: Any = None) -> None:
        self.exported.pop(path, None)

    async def call(self, message: Message) -> Any:
        self.calls.append(message)
        return SimpleNamespace(
            message_type=MessageType.ERROR,
            error_name="org.freedesktop.DBus.Error.ServiceUnknown",
            body=[],
        )

    def disconnect(self) -> None:
        self.disconnected = True


async def test_host_bridge_item_lifecycle_and_theme_preservation(tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="hybrid", target="user@vm", cid=3)
    icon_cache = IconCacheManager(cfg, paths)
    created_buses: list[_FakeItemBus] = []

    def factory() -> _FakeItemBus:
        bus = _FakeItemBus()
        created_buses.append(bus)
        return bus

    bridge = HostTrayBridge(
        cfg,
        paths=paths,
        icon_cache=icon_cache,
        item_bus_factory=factory,
    )
    png = make_png_bytes()
    key = ":1.5/StatusNotifierItem"
    root = protocol.MenuNodeWire(
        id=0,
        props={"label": protocol.DbusVariantWire(t="s", v="Root")},
    )
    initial_state = make_state(
        IconName="demo-icon",
        ThemeFiles={"demo-icon.png": base64.b64encode(png).decode("ascii")},
        MenuPath="/MenuBar",
    )
    await bridge.handle_guest_event(
        protocol.TrayItemAddedEvent(
            key=key,
            state=initial_state,
            menu=protocol.MenuLayoutWire(revision=2, root=root),
        )
    )
    assert key in bridge.items
    item = bridge.items[key]
    assert item.sni is not None
    assert item.menu is not None
    assert len(created_buses) == 1
    item_bus = created_buses[0]
    assert set(item_bus.exported) == {"/StatusNotifierItem", "/MenuBar"}
    assert item_bus.exported["/StatusNotifierItem"] is item.sni
    assert item_bus.exported["/MenuBar"] is item.menu
    assert item_bus.names
    assert item_bus.names[0].startswith(f"org.kde.StatusNotifierItem-{os.getpid()}-")
    register_calls = [
        message
        for message in item_bus.calls
        if message.member == "RegisterStatusNotifierItem"
    ]
    assert register_calls
    assert register_calls[0].destination == "org.kde.StatusNotifierWatcher"
    assert register_calls[0].body == [item_bus.names[0]]

    theme_dir = Path(item.sni.host_theme_dir)
    assert theme_dir.is_dir()
    assert (theme_dir / "demo-icon.png").read_bytes() == png

    queue: asyncio.Queue[bytes] = asyncio.Queue()
    bridge._command_queue = queue
    try:
        item.sni.Activate.__wrapped__(item.sni, 4, 5)
        item.menu.Event.__wrapped__(item.menu, 1, "opened", Variant("i", 0), 77)
        assert protocol.decode_jsonl(
            queue.get_nowait(),
            protocol.TrayHostCommand,
        ) == protocol.ActivateCmd(key=key, x=4, y=5)
        assert protocol.decode_jsonl(
            queue.get_nowait(),
            protocol.TrayHostCommand,
        ) == protocol.MenuEventCmd(
            key=key,
            menu_id=1,
            event_id="opened",
            timestamp=77,
        )
    finally:
        bridge._command_queue = None

    updated_state = make_state(
        IconName="demo-icon",
        ThemeFiles=None,
        MenuPath="/MenuBar",
    )
    await bridge.handle_guest_event(
        protocol.TrayItemUpdatedEvent(key=key, state=updated_state)
    )
    assert item.sni.host_theme_dir == str(theme_dir)
    assert (theme_dir / "demo-icon.png").read_bytes() == png

    await bridge.handle_guest_event(
        protocol.TrayMenuUpdatedEvent(
            key=key,
            menu=protocol.MenuLayoutWire(revision=3, root=root),
        )
    )
    assert item.menu.revision == 3

    await bridge.handle_guest_event(protocol.TrayItemRemovedEvent(key=key))
    assert key not in bridge.items
    assert item_bus.disconnected
    assert item_bus.exported == {}
    await bridge.shutdown()


# ------------------------------------------------------------------------------
# Guest event line decoding
# ------------------------------------------------------------------------------


def test_decode_guest_event_line_raw_prefixed_and_logs() -> None:
    event = protocol.TrayItemRemovedEvent(key=":1.9/StatusNotifierItem")
    assert decode_guest_event_line(protocol.encode_jsonl(event)) == event
    assert decode_guest_event_line(protocol.encode_tray_event(event)) == event
    assert decode_guest_event_line(protocol.encode_jsonl(event).decode("utf-8")) == event
    assert decode_guest_event_line(protocol.encode_tray_event(event).decode("utf-8")) == event
    assert decode_guest_event_line(b"[TRAY] diagnostic output\n") is None
    assert decode_guest_event_line(b"") is None
    assert decode_guest_event_line(b"TRAY_JSON:{broken}\n") is None
    assert decode_guest_event_line(b'{"event": "unknown"}\n') is None


# ------------------------------------------------------------------------------
# Host SNI + dbusmenu integration over a private session bus
# ------------------------------------------------------------------------------


async def test_host_sni_and_menu_over_dbus(dbus_address: str, tmp_path: Path) -> None:
    cfg, paths = make_cfg_and_paths(tmp_path, mode="ssh", target="user@vm")
    icon_cache = IconCacheManager(cfg, paths)
    commands: list[protocol.TrayHostCommand] = []
    png = make_png_bytes()
    key = ":1.5/StatusNotifierItem"
    state = make_state(
        Title="Demo App",
        IconName="demo-icon",
        ThemeFiles={"demo-icon.png": base64.b64encode(png).decode("ascii")},
        MenuPath="/MenuBar",
        ToolTip=protocol.ToolTipWire(icon_name="demo-icon", title="Demo Tip", desc="desc"),
    )
    root = protocol.MenuNodeWire(
        id=0,
        props={"children-display": protocol.DbusVariantWire(t="s", v="submenu")},
        children=[
            protocol.MenuNodeWire(
                id=1,
                props={
                    "label": protocol.DbusVariantWire(t="s", v="_Quit"),
                    "enabled": protocol.DbusVariantWire(t="b", v=True),
                    "count": protocol.DbusVariantWire(t="u", v=0xFFFFFFFF),
                    "offset": protocol.DbusVariantWire(t="x", v=-(2**63)),
                    "big": protocol.DbusVariantWire(t="t", v=0xFFFFFFFFFFFFFFFF),
                    "ratio": protocol.DbusVariantWire(t="d", v=1.5),
                    "icon": protocol.DbusVariantWire(
                        t="ay",
                        v=base64.b64encode(b"\x01\x02").decode("ascii"),
                    ),
                    "children": protocol.DbusVariantWire(t="aas", v=[["a", "b"]]),
                },
                children=[
                    protocol.MenuNodeWire(
                        id=2,
                        props={"label": protocol.DbusVariantWire(t="s", v="Open")},
                    )
                ],
            )
        ],
    )
    sni = HostSNIInterface(
        key,
        state,
        send_command=commands.append,
        icon_cache=icon_cache,
        vm_label=cfg.vm_label,
    )
    menu = HostDbusMenuInterface(key, send_command=commands.append)
    menu.update_menu(protocol.MenuLayoutWire(revision=7, root=root))

    bus = await MessageBus(bus_address=dbus_address).connect()
    await bus.request_name("org.example.HostTrayItem")
    bus.export("/StatusNotifierItem", sni)
    bus.export("/MenuBar", menu)
    client = await MessageBus(bus_address=dbus_address).connect()
    signals: list[tuple[str, list[Any]]] = []

    def _on_message(message: Message) -> None:
        if (
            message.message_type == MessageType.SIGNAL
            and message.interface == "org.kde.StatusNotifierItem"
        ):
            signals.append((message.member or "", list(message.body or [])))

    client.add_message_handler(_on_message)
    try:
        await client.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=["type='signal',interface='org.kde.StatusNotifierItem'"],
            )
        )

        props_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/StatusNotifierItem",
                interface="org.freedesktop.DBus.Properties",
                member="GetAll",
                signature="s",
                body=["org.kde.StatusNotifierItem"],
            )
        )
        assert props_reply.message_type == MessageType.METHOD_RETURN
        props = props_reply.body[0]
        assert props["Title"].value == "Demo App [vm]"
        assert props["ToolTip"].value[2] == "Demo Tip [vm]"
        assert props["Menu"].value == "/MenuBar"
        assert props["Id"].value.startswith("vm_")
        assert props["IconThemePath"].value == sni.host_theme_dir
        assert props["IconPixmap"].value == [(4, 4, b"\xcc\x11\x22\x33" * 16)]
        assert props["Category"].value == "ApplicationStatus"
        assert props["ItemIsMenu"].value is False

        layout_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="GetLayout",
                signature="iias",
                body=[0, -1, []],
            )
        )
        assert layout_reply.message_type == MessageType.METHOD_RETURN
        revision, root_struct = layout_reply.body
        assert revision == 7
        assert root_struct[0] == 0
        assert root_struct[1]["children-display"].value == "submenu"
        child_var = root_struct[2][0]
        assert isinstance(child_var, Variant)
        assert str(child_var.signature) == "(ia{sv}av)"
        child_props = child_var.value[1]
        assert child_props["label"].signature == "s"
        assert child_props["label"].value == "_Quit"
        assert child_props["enabled"].value is True
        assert child_props["count"].signature == "u"
        assert child_props["count"].value == 0xFFFFFFFF
        assert child_props["offset"].signature == "x"
        assert child_props["offset"].value == -(2**63)
        assert child_props["big"].signature == "t"
        assert child_props["big"].value == 0xFFFFFFFFFFFFFFFF
        assert child_props["ratio"].value == 1.5
        assert child_props["icon"].value == b"\x01\x02"
        assert child_props["children"].value == [["a", "b"]]
        grandchild_var = child_var.value[2][0]
        assert grandchild_var.value[0] == 2
        assert grandchild_var.value[1]["label"].value == "Open"

        prop_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="GetProperty",
                signature="is",
                body=[1, "label"],
            )
        )
        assert len(prop_reply.body) == 1
        assert prop_reply.body[0].signature == "s"
        assert prop_reply.body[0].value == "_Quit"

        group_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="GetGroupProperties",
                signature="aias",
                body=[[1], []],
            )
        )
        assert group_reply.body[0][0][0] == 1
        assert group_reply.body[0][0][1]["label"].value == "_Quit"

        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="Event",
                signature="isvu",
                body=[1, "clicked", Variant("i", 0), 12345],
            )
        )
        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="Event",
                signature="isvu",
                body=[1, "bogus", Variant("i", 0), 1],
            )
        )
        assert commands[-1] == protocol.MenuEventCmd(
            key=key,
            menu_id=1,
            event_id="clicked",
            timestamp=12345,
        )
        count_after_click = len(commands)

        group_events_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="EventGroup",
                signature="a(isvu)",
                body=[
                    [
                        (1, "opened", Variant("i", 0), 5),
                        (1, "hovered", Variant("i", 0), 6),
                        (1, "unknown", Variant("i", 0), 7),
                    ]
                ],
            )
        )
        assert group_events_reply.body == [[]]
        assert commands[count_after_click:] == [
            protocol.MenuEventCmd(key=key, menu_id=1, event_id="opened", timestamp=5),
            protocol.MenuEventCmd(key=key, menu_id=1, event_id="hovered", timestamp=6),
        ]

        about_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="AboutToShow",
                signature="i",
                body=[0],
            )
        )
        assert about_reply.body == [False]
        assert commands[-1] == protocol.AboutToShowCmd(key=key, menu_id=0)
        count_before_group_show = len(commands)

        about_group_reply = await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/MenuBar",
                interface="com.canonical.dbusmenu",
                member="AboutToShowGroup",
                signature="ai",
                body=[[1, 2]],
            )
        )
        assert about_group_reply.body == [[], []]
        assert commands[count_before_group_show:] == [
            protocol.AboutToShowCmd(key=key, menu_id=1),
            protocol.AboutToShowCmd(key=key, menu_id=2),
        ]

        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/StatusNotifierItem",
                interface="org.kde.StatusNotifierItem",
                member="Activate",
                signature="ii",
                body=[5, 6],
            )
        )
        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/StatusNotifierItem",
                interface="org.kde.StatusNotifierItem",
                member="SecondaryActivate",
                signature="ii",
                body=[1, 2],
            )
        )
        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/StatusNotifierItem",
                interface="org.kde.StatusNotifierItem",
                member="ContextMenu",
                signature="ii",
                body=[3, 4],
            )
        )
        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/StatusNotifierItem",
                interface="org.kde.StatusNotifierItem",
                member="Scroll",
                signature="is",
                body=[-1, "vertical"],
            )
        )
        await client.call(
            Message(
                destination="org.example.HostTrayItem",
                path="/StatusNotifierItem",
                interface="org.kde.StatusNotifierItem",
                member="ProvideXdgActivationToken",
                signature="s",
                body=["tok-1"],
            )
        )
        assert commands[-5:] == [
            protocol.ActivateCmd(key=key, x=5, y=6),
            protocol.SecondaryActivateCmd(key=key, x=1, y=2),
            protocol.ContextMenuCmd(key=key, x=3, y=4),
            protocol.ScrollCmd(key=key, delta=-1, orientation="vertical"),
            protocol.ProvideTokenCmd(key=key, token="tok-1"),
        ]

        updated_state = make_state(
            Title="Demo App",
            IconName="demo-icon",
            ThemeFiles=None,
            MenuPath="/MenuBar",
        )
        sni.apply_state(updated_state, emit_signals=True)
        await _wait_until(lambda: len(signals) >= 6, message="SNI update signals")
        members = [member for member, _body in signals]
        assert "NewIcon" in members
        assert "NewTitle" in members
        assert any(
            member == "NewStatus" and body == ["Active"]
            for member, body in signals
        )
        assert Path(sni.host_theme_dir).joinpath("demo-icon.png").is_file()
    finally:
        with contextlib.suppress(Exception):
            client.disconnect()
        with contextlib.suppress(Exception):
            bus.disconnect()
