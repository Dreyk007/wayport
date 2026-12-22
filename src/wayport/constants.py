# SPDX-License-Identifier: GPL-3.0-or-later
"""Constants, transport defaults, wire masks, and exception hierarchy for wayport."""

from __future__ import annotations

import socket
import struct
from typing import Literal

# ------------------------------------------------------------------------------
# Transport and policy types
# ------------------------------------------------------------------------------

TransportMode = Literal["hybrid", "vsock", "ssh"]
VALID_MODES: tuple[TransportMode, ...] = ("hybrid", "vsock", "ssh")
MODE_ALIASES: dict[str, TransportMode] = {"socket": "vsock"}

CompressionMode = Literal["none", "lz4", "zstd"]
VALID_COMPRESSIONS: tuple[CompressionMode, ...] = ("none", "lz4", "zstd")

MimeTypesPolicy = Literal["none", "custom-schemes", "schemes", "all"]
VALID_MIMETYPES_POLICIES: tuple[MimeTypesPolicy, ...] = ("none", "custom-schemes", "schemes", "all")

# ------------------------------------------------------------------------------
# Kernel and socket constants
# ------------------------------------------------------------------------------

VMADDR_CID_ANY: int = getattr(socket, "VMADDR_CID_ANY", 0xFFFFFFFF)
VMADDR_CID_LOCAL: int = getattr(socket, "VMADDR_CID_LOCAL", 1)
VMADDR_CID_HOST: int = getattr(socket, "VMADDR_CID_HOST", 2)
MSG_NOSIGNAL: int = getattr(socket, "MSG_NOSIGNAL", 0)
IOCTL_VM_SOCKETS_GET_LOCAL_CID: int = 0x7B9

# ------------------------------------------------------------------------------
# Transport, runtime, and bridge defaults
# ------------------------------------------------------------------------------

DEFAULT_TRANSPORT_MODE: str = "hybrid"
DEFAULT_TARGET: str = ""
DEFAULT_VSOCK_CID: int | None = None

VSOCK_CONTROL_PORT: int = 5000
VSOCK_TRAY_PORT: int = 5001
VSOCK_APP_PORT_MIN: int = 5100
VSOCK_APP_PORT_MAX: int = 5999
ALLOW_VSOCK_SCRIPT_SYNC: bool = True

STREAM_CHUNK_SIZE: int = 262144
STREAM_MASK_FLUSH_TIMEOUT_SEC: float = 0.005

WAYPIPE_COMPRESSION_VSOCK: CompressionMode = "none"
WAYPIPE_COMPRESSION_SSH: CompressionMode = "lz4"
WAYPIPE_NO_GPU_VSOCK: bool = True
WAYPIPE_NO_GPU_SSH: bool = True
MASK_IDLE_INHIBIT: bool = True
MASK_LEGACY_WAYPIPE_PROTOCOLS: bool = True
DEBUG_LOGGING: bool = False

SSH_CONNECT_TIMEOUT: int = 10
SSH_SERVER_ALIVE_INTERVAL: int = 15
SSH_SERVER_ALIVE_COUNT_MAX: int = 3
SSH_EXTRA_OPTIONS: tuple[str, ...] = ()

GUEST_BIN_DIR: str = "~/.local/bin"
GUEST_LOCALE: str = "C.UTF-8"
ENABLE_PORTAL_ROUTING: bool = True
ENABLE_SINGLETON_TAKEOVER: bool = True
VULKAN_USE_LVP: bool = True
FAST_FORK_THRESHOLD_SEC: int = 3

AUTO_START_TRAY_ON_RUN: bool = True
TRAY_RECONNECT_DELAY_SEC: float = 3.0
TRAY_ACCEPT_TIMEOUT_SEC: float = 10.0
TRAY_SCAN_INTERVAL_MS: int = 2000
TRAY_QUIT_WATCHDOG_DELAY_SEC: float = 0.8
TRAY_QUIT_WINDOW_SEC: float = 5.0
TRAY_ICON_SIZE: int = 48
TRAY_MAX_ICON_BYTES: int = 524288
TRAY_MAX_PIXMAP_DIMENSION: int = 1024
TRAY_MAX_PIXMAP_BYTES: int = TRAY_MAX_PIXMAP_DIMENSION * TRAY_MAX_PIXMAP_DIMENSION * 4
TRAY_MAX_THEME_FILES: int = 32

DESKTOP_BADGE_FORMAT: str = "{name} [{vm}]"

GUEST_WRAPPER_NAME = "wayport-wrapper"
GUEST_TRAY_AGENT_NAME = "wayport-tray-agent"
GUEST_CONTROL_DAEMON_NAME = "wayport-daemon"
GUEST_SYSTEMD_UNIT_NAME = "wayport-guest.service"

# ------------------------------------------------------------------------------
# Guest discovery and application launch lists
# ------------------------------------------------------------------------------

IGNORED_GUEST_PROCS: frozenset[str] = frozenset({
    "plasmashell",
    "kded6",
    "kded5",
    "discovernotifier",
    "kalendarac",
    "kdeconnectd",
    "org_kde_powerdevil",
    "polkit-kde-authentication-agent-1",
    "xdg-desktop-portal-kde",
    "kaccess",
    "klipper",
    "kmix",
    "kwalletd6",
    "ibus-ui-gtk3",
    "fcitx5",
})

IGNORED_TRAY_IDS: frozenset[str] = frozenset({
    "discover notifier",
    "kalendarac",
    "kdeconnect",
    "klipper",
})

# Chromium / Electron executables requiring explicit Wayland & KWallet6 CLI flags.
# The terminal `claude` CLI is intentionally excluded; only the GUI `claude-desktop`
# application is a Chromium binary.
CHROMIUM_BINARIES: tuple[str, ...] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "microsoft-edge",
    "vivaldi",
    "claude-desktop",
    "antigravity",
    "code",
    "codium",
    "cursor",
    "windsurf",
    "qoder",
    "trae",
    "kiro",
    "obsidian",
    "slack",
    "discord",
)

CHROMIUM_EXTRA_FLAGS: tuple[str, ...] = (
    "--ozone-platform=wayland",
    "--password-store=kwallet6",
)

AUTO_DETECT_ELECTRON: bool = True
ELECTRON_SHM_NUDGE_APPS: tuple[str, ...] = ("qoder",)
ELECTRON_SHM_NUDGE_DELAY_SEC: float = 2.5

DESKTOP_APP_SEARCH_DIRS: tuple[str, ...] = (
    "~/.local/share/applications",
    "~/.local/share/flatpak/exports/share/applications",
    "/var/lib/flatpak/exports/share/applications",
    "/usr/local/share/applications",
    "/usr/share/applications",
    "/var/lib/snapd/desktop/applications",
)

ICON_SEARCH_DIRS: tuple[str, ...] = (
    "~/.local/share/icons/hicolor/scalable/apps",
    "~/.local/share/icons/hicolor/256x256/apps",
    "~/.local/share/icons/hicolor/128x128/apps",
    "~/.local/share/icons/hicolor/64x64/apps",
    "~/.local/share/icons/hicolor/48x48/apps",
    "/var/lib/flatpak/exports/share/icons/hicolor/scalable/apps",
    "/var/lib/flatpak/exports/share/icons/hicolor/256x256/apps",
    "/var/lib/flatpak/exports/share/icons/hicolor/128x128/apps",
    "/usr/share/icons/hicolor/scalable/apps",
    "/usr/share/icons/hicolor/512x512/apps",
    "/usr/share/icons/hicolor/256x256/apps",
    "/usr/share/icons/hicolor/128x128/apps",
    "/usr/share/icons/hicolor/64x64/apps",
    "/usr/share/icons/hicolor/48x48/apps",
    "/usr/share/icons/breeze/apps/48",
    "/usr/share/pixmaps",
)

# ------------------------------------------------------------------------------
# Wayland wire-level global masking (length-prefixed wl_registry.global strings)
# ------------------------------------------------------------------------------


def _make_wayland_global_mask(interface: str, replacement: str) -> tuple[bytes, bytes]:
    """Builds a length-prefixed Wayland wire string replacement for wl_registry.global."""
    raw_in = interface.encode("ascii")
    raw_out = replacement.encode("ascii")
    assert len(raw_in) == len(raw_out)
    hdr = struct.pack("<I", len(raw_in) + 1)
    return hdr + raw_in + b"\x00", hdr + raw_out + b"\x00"


IDLE_INHIBIT_MASK: tuple[bytes, bytes] = _make_wayland_global_mask(
    "zwp_idle_inhibit_manager_v1",
    "zwp_idle_inhibit_disabledv1",
)

# Protocols tracked by Rust waypipe 0.10+/0.11+ (with FDs or object state) that legacy
# C waypipe 0.8.x does not know and would otherwise pass through untranslated, causing
# wire desynchronization (e.g. `invalid method 2048` on ext_data_control_offer_v1).
LEGACY_WAYPIPE_PROTOCOL_MASKS: tuple[tuple[bytes, bytes], ...] = (
    _make_wayland_global_mask("ext_data_control_manager_v1", "ext_data_control_disabledv1"),
    _make_wayland_global_mask("wp_color_manager_v1", "wp_color_disabledv1"),
    _make_wayland_global_mask("xdg_toplevel_icon_manager_v1", "xdg_toplevel_icon_disabledv1"),
    _make_wayland_global_mask("wl_fixes", "wl_fix00"),
    _make_wayland_global_mask("wp_linux_drm_syncobj_manager_v1", "wp_linux_drm_syncobj_disabledv1"),
    _make_wayland_global_mask("wp_security_context_manager_v1", "wp_security_context_disabledv1"),
    _make_wayland_global_mask("ext_image_copy_capture_manager_v1", "ext_image_copy_capture_disabledv1"),
)

# ------------------------------------------------------------------------------
# Exception hierarchy
# ------------------------------------------------------------------------------


class WayportError(RuntimeError):
    """Base exception for wayport runtime failures."""


class TransportError(WayportError):
    """Raised when a host-to-guest transport operation fails."""


class ProtocolError(WayportError):
    """Raised when a wire message cannot be decoded or fails schema validation."""


class ConfigError(ValueError):
    """Raised for invalid configuration values or malformed config files."""
