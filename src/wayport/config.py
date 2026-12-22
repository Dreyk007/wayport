# SPDX-License-Identifier: GPL-3.0-or-later
"""XDG path resolution, config.toml schema, and RuntimeConfig resolution."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import msgspec
import msgspec.toml

from wayport.constants import (
    CHROMIUM_BINARIES,
    CHROMIUM_EXTRA_FLAGS,
    DEBUG_LOGGING,
    DEFAULT_TARGET,
    DEFAULT_TRANSPORT_MODE,
    DEFAULT_VSOCK_CID,
    DESKTOP_BADGE_FORMAT,
    ELECTRON_SHM_NUDGE_APPS,
    GUEST_BIN_DIR,
    GUEST_LOCALE,
    MASK_IDLE_INHIBIT,
    MASK_LEGACY_WAYPIPE_PROTOCOLS,
    MODE_ALIASES,
    SSH_CONNECT_TIMEOUT,
    SSH_EXTRA_OPTIONS,
    VALID_COMPRESSIONS,
    VALID_MIMETYPES_POLICIES,
    VALID_MODES,
    VMADDR_CID_ANY,
    VSOCK_APP_PORT_MAX,
    VSOCK_APP_PORT_MIN,
    VSOCK_CONTROL_PORT,
    VSOCK_TRAY_PORT,
    WAYPIPE_COMPRESSION_SSH,
    WAYPIPE_COMPRESSION_VSOCK,
    WAYPIPE_NO_GPU_SSH,
    WAYPIPE_NO_GPU_VSOCK,
    CompressionMode,
    ConfigError,
    MimeTypesPolicy,
    TransportMode,
)

# ------------------------------------------------------------------------------
# XDG base directory resolution
# ------------------------------------------------------------------------------


@dataclass(frozen=True)
class HostPaths:
    """Resolved per-user XDG paths used on the host."""

    config_dir: Path
    config_file: Path
    apps_dir: Path
    icons_dir: Path
    cache_dir: Path
    tray_icons_dir: Path
    systemd_user_dir: Path
    runtime_dir: Path


def _xdg_dir(env: Mapping[str, str], key: str, default: Path) -> Path:
    raw = env.get(key, "")
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return default


def resolve_host_paths(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    uid: int | None = None,
) -> HostPaths:
    """Resolves host XDG paths per the Freedesktop Base Directory specification.

    Relative or empty XDG_* environment values are ignored and replaced with
    their specification defaults.
    """
    effective_env: Mapping[str, str] = os.environ if env is None else env
    if home is None:
        env_home = effective_env.get("HOME")
        resolved_home = Path(env_home) if env_home else Path.home()
    else:
        resolved_home = home
    resolved_uid = uid if uid is not None else os.getuid()

    config_home = _xdg_dir(effective_env, "XDG_CONFIG_HOME", resolved_home / ".config")
    data_home = _xdg_dir(effective_env, "XDG_DATA_HOME", resolved_home / ".local" / "share")
    cache_home = _xdg_dir(effective_env, "XDG_CACHE_HOME", resolved_home / ".cache")
    runtime_dir = _xdg_dir(effective_env, "XDG_RUNTIME_DIR", Path(f"/run/user/{resolved_uid}"))

    cache_dir = cache_home / "wayport"
    return HostPaths(
        config_dir=config_home / "wayport",
        config_file=config_home / "wayport" / "config.toml",
        apps_dir=data_home / "applications",
        icons_dir=data_home / "icons" / "wayport",
        cache_dir=cache_dir,
        tray_icons_dir=cache_dir / "tray-icons",
        systemd_user_dir=config_home / "systemd" / "user",
        runtime_dir=runtime_dir,
    )


# ------------------------------------------------------------------------------
# config.toml models
# ------------------------------------------------------------------------------


class DefaultsConfig(msgspec.Struct, forbid_unknown_fields=True):
    """Values from the [defaults] table of config.toml."""

    mode: str = DEFAULT_TRANSPORT_MODE
    target: str = DEFAULT_TARGET
    cid: int | None = DEFAULT_VSOCK_CID
    control_port: int = VSOCK_CONTROL_PORT
    tray_port: int = VSOCK_TRAY_PORT
    app_port_min: int = VSOCK_APP_PORT_MIN
    app_port_max: int = VSOCK_APP_PORT_MAX
    compression_vsock: str = WAYPIPE_COMPRESSION_VSOCK
    compression_ssh: str = WAYPIPE_COMPRESSION_SSH
    no_gpu_vsock: bool = WAYPIPE_NO_GPU_VSOCK
    no_gpu_ssh: bool = WAYPIPE_NO_GPU_SSH
    mimetypes: str = "none"
    badge_format: str = DESKTOP_BADGE_FORMAT
    auto_start_tray: bool = True
    enable_portal_routing: bool = True
    enable_singleton_takeover: bool = True
    vulkan_use_lvp: bool = True
    guest_bin_dir: str = GUEST_BIN_DIR
    guest_locale: str = GUEST_LOCALE
    mask_idle_inhibit: bool = MASK_IDLE_INHIBIT
    mask_legacy_waypipe_protocols: bool = MASK_LEGACY_WAYPIPE_PROTOCOLS
    ssh_connect_timeout: int = SSH_CONNECT_TIMEOUT
    ssh_extra_options: tuple[str, ...] = SSH_EXTRA_OPTIONS
    chromium_binaries: tuple[str, ...] = CHROMIUM_BINARIES
    chromium_extra_flags: tuple[str, ...] = CHROMIUM_EXTRA_FLAGS
    electron_shm_nudge_apps: tuple[str, ...] = ELECTRON_SHM_NUDGE_APPS
    debug: bool = DEBUG_LOGGING


class TargetProfileConfig(msgspec.Struct, forbid_unknown_fields=True):
    """Optional overrides from a [targets.<name>] table of config.toml."""

    target: str | None = None
    mode: str | None = None
    cid: int | None = None
    label: str | None = None
    control_port: int | None = None
    tray_port: int | None = None
    compression: str | None = None
    no_gpu: bool | None = None
    mimetypes: str | None = None
    auto_start_tray: bool | None = None
    enable_portal_routing: bool | None = None
    enable_singleton_takeover: bool | None = None
    vulkan_use_lvp: bool | None = None


class FileConfig(msgspec.Struct, forbid_unknown_fields=True):
    """Top-level schema of config.toml."""

    defaults: DefaultsConfig = msgspec.field(default_factory=DefaultsConfig)
    targets: dict[str, TargetProfileConfig] = msgspec.field(default_factory=dict)


def resolve_config_path(path: Path | None = None, *, env: Mapping[str, str] | None = None) -> Path:
    """Resolves the config file path: --config > WAYPORT_CONFIG > XDG default."""
    if path is not None:
        return Path(path).expanduser()
    effective_env: Mapping[str, str] = os.environ if env is None else env
    env_path = effective_env.get("WAYPORT_CONFIG", "")
    if env_path:
        return Path(env_path).expanduser()
    return resolve_host_paths(env=effective_env).config_file


def load_config_file(path: Path | None = None, *, env: Mapping[str, str] | None = None) -> FileConfig:
    """Loads and validates config.toml, returning defaults when absent from XDG.

    An explicitly requested path (argument or WAYPORT_CONFIG) must exist;
    a missing default XDG config file yields default configuration.
    """
    effective_env: Mapping[str, str] = os.environ if env is None else env
    explicit = path is not None or bool(effective_env.get("WAYPORT_CONFIG", ""))
    config_path = resolve_config_path(path, env=effective_env)
    if not config_path.is_file():
        if explicit:
            raise ConfigError(f"Config file not found: {config_path}")
        return FileConfig()
    try:
        raw = config_path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Failed to read config file {config_path}: {exc}") from exc
    try:
        return msgspec.toml.decode(raw, type=FileConfig)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise ConfigError(f"Invalid config file {config_path}: {exc}") from exc


def render_default_config_toml() -> str:
    """Returns a documented TOML template that decodes as a valid FileConfig."""
    chromium = ", ".join(f'"{name}"' for name in CHROMIUM_BINARIES)
    extra_flags = ", ".join(f'"{flag}"' for flag in CHROMIUM_EXTRA_FLAGS)
    nudge_apps = ", ".join(f'"{name}"' for name in ELECTRON_SHM_NUDGE_APPS)
    return f"""# wayport configuration file (v0.3.0)
#
# Default location (XDG Base Directory Specification):
#   $XDG_CONFIG_HOME/wayport/config.toml  (default: ~/.config/wayport/config.toml)
#
# Precedence (highest to lowest):
#   1. Explicit CLI flags (--mode, --target, --compression, ...)
#   2. WAYPORT_* environment variables
#   3. Matching [targets.<name>] profile
#   4. [defaults] values below
#   5. Built-in defaults
#
# Edit a value and remove the leading `# ` to enable it.

[defaults]
# Transport mode: "hybrid" (SSH control + VSOCK data), "vsock" (pure VSOCK),
# or "ssh" (pure SSH).
# mode = "hybrid"

# Default guest connection target: "user@host" or "vsock://<CID>".
# target = ""

# Default guest AF_VSOCK CID (must be >= 3 when set).
# cid = 3

# AF_VSOCK ports (1..65535). control_port != tray_port, and neither port may
# fall inside [app_port_min, app_port_max].
# control_port = 5000
# tray_port = 5001
# app_port_min = 5100
# app_port_max = 5999

# Waypipe compression per transport mode: "none", "lz4", or "zstd".
# compression_vsock = "none"
# compression_ssh = "lz4"
# no_gpu_vsock = true
# no_gpu_ssh = true

# Desktop Export MIME policy: "none", "custom-schemes", "schemes", or "all".
# mimetypes = "none"

# Launcher badge format; {{name}} is the app name and {{vm}} is the VM label.
# badge_format = "{{name}} [{{vm}}]"

# Tray bridge and guest wrapper behavior.
# auto_start_tray = true
# enable_portal_routing = true
# enable_singleton_takeover = true
# vulkan_use_lvp = true
# guest_bin_dir = "~/.local/bin"
# guest_locale = "C.UTF-8"
# mask_idle_inhibit = true
# mask_legacy_waypipe_protocols = true

# SSH connection settings.
# ssh_connect_timeout = 10
# ssh_extra_options = []

# Chromium / Electron launch integration lists.
# chromium_binaries = [{chromium}]
# chromium_extra_flags = [{extra_flags}]
# electron_shm_nudge_apps = [{nudge_apps}]

# Enable verbose diagnostic logging (also WAYPORT_DEBUG=1 or --debug).
# debug = false

# ------------------------------------------------------------------------------
# Named target profiles (optional)
# ------------------------------------------------------------------------------
# Activate a profile with `wayport -t work list` (or WAYPORT_TARGET=work).
#
# [targets.work]
# target = "alice@work-vm.local"
# mode = "hybrid"
# cid = 3
# label = "work"
# control_port = 5000
# tray_port = 5001
# compression = "none"
# no_gpu = true
# mimetypes = "none"
# auto_start_tray = true
# enable_portal_routing = true
# enable_singleton_takeover = true
# vulkan_use_lvp = true
"""


# ------------------------------------------------------------------------------
# RuntimeConfig and 5-level precedence resolution
# ------------------------------------------------------------------------------


@dataclass(frozen=True)
class RuntimeConfig:
    """Resolved runtime configuration after merging CLI, env, profiles, and defaults."""

    mode: TransportMode
    vm_target: str
    vsock_cid: int | None
    vm_label: str
    vm_slug: str
    compression: CompressionMode
    no_gpu: bool
    mask_idle_inhibit: bool
    vsock_control_port: int
    vsock_tray_port: int
    compression_explicit: bool = False
    no_gpu_explicit: bool = False
    mask_legacy_waypipe_protocols: bool = MASK_LEGACY_WAYPIPE_PROTOCOLS
    debug: bool = DEBUG_LOGGING
    app_port_min: int = VSOCK_APP_PORT_MIN
    app_port_max: int = VSOCK_APP_PORT_MAX
    mimetypes: MimeTypesPolicy = "none"
    profile_name: str | None = None
    explicit_config_path: str | None = None
    target_id: str = ""
    target_cache_key: str = ""
    auto_start_tray: bool = True
    badge_format: str = DESKTOP_BADGE_FORMAT
    enable_portal_routing: bool = True
    enable_singleton_takeover: bool = True
    vulkan_use_lvp: bool = True
    guest_bin_dir: str = GUEST_BIN_DIR
    guest_locale: str = GUEST_LOCALE
    ssh_connect_timeout: int = SSH_CONNECT_TIMEOUT
    ssh_extra_options: tuple[str, ...] = SSH_EXTRA_OPTIONS
    chromium_binaries: tuple[str, ...] = CHROMIUM_BINARIES
    chromium_extra_flags: tuple[str, ...] = CHROMIUM_EXTRA_FLAGS
    electron_shm_nudge_apps: tuple[str, ...] = ELECTRON_SHM_NUDGE_APPS

    @property
    def systemd_service_name(self) -> str:
        return f"wayport-tray-{self.vm_slug}.service"

    @property
    def effective_mask_idle_inhibit(self) -> bool:
        return self.mask_idle_inhibit and self.compression == "none"

    @property
    def effective_mask_legacy_protocols(self) -> bool:
        return self.mask_legacy_waypipe_protocols and self.compression == "none"

    def cli_target_args(self) -> list[str]:
        """Builds canonical CLI flags to reproduce this config from .desktop or systemd."""
        args: list[str] = []
        if self.explicit_config_path is not None:
            args.extend(["--config", self.explicit_config_path])
        args.extend(["--mode", self.mode])
        if self.profile_name is not None:
            args.extend(["--target", self.profile_name])
            if self.vsock_cid is not None:
                args.extend(["--cid", str(self.vsock_cid)])
        elif self.mode == "vsock":
            if self.vsock_cid is not None:
                args.extend(["--cid", str(self.vsock_cid)])
            if self.vm_label and self.vm_label != f"cid-{self.vsock_cid}":
                args.extend(["--target", self.vm_label])
        else:
            args.extend(["--target", self.vm_target])
            if self.vsock_cid is not None:
                args.extend(["--cid", str(self.vsock_cid)])

        if self.compression_explicit:
            args.extend(["--compression", self.compression])
        if self.no_gpu_explicit:
            args.append("--no-gpu" if self.no_gpu else "--gpu")
        if self.vsock_control_port != VSOCK_CONTROL_PORT:
            args.extend(["--control-port", str(self.vsock_control_port)])
        if self.vsock_tray_port != VSOCK_TRAY_PORT:
            args.extend(["--tray-port", str(self.vsock_tray_port)])
        return args


def _parse_bool_env(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ConfigError(
        f"Environment variable {name} must be a boolean (1/0/true/false/yes/no/on/off), "
        f"got {raw!r}."
    )


def _parse_int_env(env: Mapping[str, str], name: str, default: int | None = None) -> int | None:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def normalize_mode(raw_mode: str) -> TransportMode:
    mode = raw_mode.strip().lower()
    mode = MODE_ALIASES.get(mode, mode)
    if mode not in VALID_MODES:
        raise ConfigError(
            f"Unsupported transport mode {raw_mode!r}. Expected one of: hybrid, vsock (socket), ssh."
        )
    return mode


def normalize_compression(raw_compression: str) -> CompressionMode:
    comp = raw_compression.strip().lower()
    if comp not in VALID_COMPRESSIONS:
        raise ConfigError(f"Unsupported compression {raw_compression!r}. Choose from: none, lz4, zstd.")
    return comp


def normalize_mimetypes(raw_policy: str) -> MimeTypesPolicy:
    policy = raw_policy.strip().lower()
    if policy not in VALID_MIMETYPES_POLICIES:
        allowed = ", ".join(VALID_MIMETYPES_POLICIES)
        raise ConfigError(f"Unsupported mimetypes policy {raw_policy!r}. Choose from: {allowed}.")
    return policy


def sanitize_vm_label(vm_target: str) -> str:
    """Extracts a human-readable host label from an SSH target or VSOCK URI."""
    cleaned = vm_target.strip()
    lowered = cleaned.lower()
    if lowered.startswith("vsock://"):
        cleaned = f"cid-{cleaned[len('vsock://'):]}"
    elif lowered.startswith("cid:"):
        cleaned = f"cid-{cleaned[len('cid:'):]}"
    return cleaned.split("@", 1)[-1]


def slugify_vm_label(label: str) -> str:
    """Converts a VM label into a safe filename / systemd unit identifier."""
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", label.strip()).strip("-.")
    return slug or "default"


def _validate_port(name: str, value: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1 or value > 65535:
        raise ConfigError(f"Port {name} must be an integer in range 1..65535, got {value!r}.")
    return value


def _validate_cid(cid: int | None) -> None:
    if cid is None:
        return
    if cid < 3:
        raise ConfigError(
            f"Guest VSOCK CID must be >= 3 (0=hypervisor, 1=local, 2=host), got {cid}."
        )
    if cid >= VMADDR_CID_ANY:
        raise ConfigError(f"Guest VSOCK CID must be < VMADDR_CID_ANY ({VMADDR_CID_ANY}), got {cid}.")


def build_runtime_config(
    *,
    mode: str | None = None,
    vm_target: str | None = None,
    vsock_cid: int | None = None,
    compression: str | None = None,
    no_gpu: bool | None = None,
    tray_port: int | None = None,
    control_port: int | None = None,
    mask_idle_inhibit: bool | None = None,
    mask_legacy_waypipe_protocols: bool | None = None,
    debug: bool | None = None,
    mimetypes: str | None = None,
    auto_start_tray: bool | None = None,
    require_target: bool = True,
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> RuntimeConfig:
    """Merges CLI flags > WAYPORT_* env > target profile > [defaults] > built-ins."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    file_cfg = load_config_file(config_path, env=effective_env)
    defaults = file_cfg.defaults

    env_config_path = effective_env.get("WAYPORT_CONFIG", "")
    if config_path is not None:
        explicit_config_path: str | None = str(Path(config_path).expanduser().resolve())
    elif env_config_path:
        explicit_config_path = str(Path(env_config_path).expanduser().resolve())
    else:
        explicit_config_path = None

    ssh_connect_timeout = defaults.ssh_connect_timeout
    if (
        not isinstance(ssh_connect_timeout, int)
        or isinstance(ssh_connect_timeout, bool)
        or ssh_connect_timeout < 1
    ):
        raise ConfigError(
            f"ssh_connect_timeout must be an integer >= 1, got {ssh_connect_timeout!r}."
        )

    env_mode = effective_env.get("WAYPORT_MODE")
    env_target = effective_env.get("WAYPORT_TARGET")
    env_comp = effective_env.get("WAYPORT_COMPRESSION")
    env_mimetypes = effective_env.get("WAYPORT_MIMETYPES")

    if vm_target is not None:
        selector = vm_target
    elif env_target:
        selector = env_target
    else:
        selector = defaults.target
    selector_clean = selector.strip()

    profile = file_cfg.targets.get(selector_clean) if selector_clean else None
    profile_name = selector_clean if profile is not None else None

    env_cid = _parse_int_env(effective_env, "WAYPORT_CID", None)
    resolved_cid: int | None
    if vsock_cid is not None:
        resolved_cid = vsock_cid
    elif env_cid is not None:
        resolved_cid = env_cid
    elif profile is not None and profile.cid is not None:
        resolved_cid = profile.cid
    elif defaults.cid is not None:
        resolved_cid = defaults.cid
    else:
        resolved_cid = None

    prelim_target = (profile.target or "").strip() if profile is not None else selector_clean
    inferred_vsock_from_uri = False
    cid_from_uri: int | None = None
    prelim_lower = prelim_target.lower()
    if prelim_lower.startswith("vsock://"):
        scheme_len = len("vsock://")
    elif prelim_lower.startswith("cid:"):
        scheme_len = len("cid:")
    else:
        scheme_len = 0
    if scheme_len:
        suffix = prelim_target[scheme_len:]
        if not re.fullmatch(r"-?[0-9]+", suffix):
            raise ConfigError(
                f"Invalid VSOCK target URI {prelim_target!r}: expected integer CID >= 3."
            )
        cid_from_uri = int(suffix)
        _validate_cid(cid_from_uri)
        inferred_vsock_from_uri = True
    if cid_from_uri is not None and resolved_cid is None:
        resolved_cid = cid_from_uri

    if mode is not None:
        resolved_mode = normalize_mode(mode)
    elif env_mode:
        resolved_mode = normalize_mode(env_mode)
    elif profile is not None and profile.mode is not None:
        resolved_mode = normalize_mode(profile.mode)
    elif inferred_vsock_from_uri or (resolved_cid is not None and not prelim_target):
        resolved_mode = "vsock"
    else:
        resolved_mode = normalize_mode(defaults.mode)

    if profile is not None:
        if profile.target:
            raw_vm = profile.target.strip()
        elif resolved_mode == "vsock" and resolved_cid is not None:
            raw_vm = f"vsock://{resolved_cid}"
        else:
            raw_vm = ""
    else:
        raw_vm = selector_clean

    if (
        resolved_mode == "vsock"
        and resolved_cid is None
        and re.fullmatch(r"-?[0-9]+", raw_vm)
    ):
        resolved_cid = int(raw_vm)

    _validate_cid(resolved_cid)

    if require_target:
        if resolved_mode == "vsock":
            if resolved_cid is None:
                raise ConfigError(
                    "VSOCK mode requires a guest CID. Pass --cid <N> (or --target vsock://<N>) "
                    "or set DEFAULT_VSOCK_CID / WAYPORT_CID."
                )
        elif not raw_vm:
            raise ConfigError(
                f"Mode '{resolved_mode}' requires a target. Pass --target user@host "
                "or set DEFAULT_TARGET / WAYPORT_TARGET."
            )

    if profile is not None:
        vm_label = profile.label or profile_name or "vm"
    elif resolved_mode == "vsock":
        raw_vm_lower = raw_vm.lower()
        if raw_vm and not raw_vm.isdigit() and not raw_vm_lower.startswith(("vsock://", "cid:")):
            vm_label = sanitize_vm_label(raw_vm)
        elif resolved_cid is not None:
            vm_label = f"cid-{resolved_cid}"
        else:
            vm_label = "vsock"
    else:
        vm_label = sanitize_vm_label(raw_vm) if raw_vm else "vm"
    vm_slug = slugify_vm_label(vm_label)

    if compression is not None:
        resolved_comp = normalize_compression(compression)
        compression_explicit = True
    elif env_comp:
        resolved_comp = normalize_compression(env_comp)
        compression_explicit = True
    elif profile is not None and profile.compression is not None:
        resolved_comp = normalize_compression(profile.compression)
        compression_explicit = True
    else:
        default_comp = defaults.compression_ssh if resolved_mode == "ssh" else defaults.compression_vsock
        resolved_comp = normalize_compression(default_comp)
        compression_explicit = False

    env_no_gpu = effective_env.get("WAYPORT_NO_GPU", "")
    if no_gpu is not None:
        resolved_no_gpu = no_gpu
        no_gpu_explicit = True
    elif env_no_gpu.strip() != "":
        resolved_no_gpu = _parse_bool_env(effective_env, "WAYPORT_NO_GPU", True)
        no_gpu_explicit = True
    elif profile is not None and profile.no_gpu is not None:
        resolved_no_gpu = profile.no_gpu
        no_gpu_explicit = True
    else:
        resolved_no_gpu = defaults.no_gpu_ssh if resolved_mode == "ssh" else defaults.no_gpu_vsock
        no_gpu_explicit = False

    if mask_idle_inhibit is not None:
        resolved_mask = mask_idle_inhibit
    else:
        resolved_mask = _parse_bool_env(
            effective_env, "WAYPORT_MASK_IDLE_INHIBIT", defaults.mask_idle_inhibit
        )

    if mask_legacy_waypipe_protocols is not None:
        resolved_legacy_mask = mask_legacy_waypipe_protocols
    else:
        resolved_legacy_mask = _parse_bool_env(
            effective_env,
            "WAYPORT_MASK_LEGACY_WAYPIPE_PROTOCOLS",
            defaults.mask_legacy_waypipe_protocols,
        )

    if debug is not None:
        resolved_debug = debug
    else:
        resolved_debug = _parse_bool_env(effective_env, "WAYPORT_DEBUG", defaults.debug)

    env_ctrl = _parse_int_env(effective_env, "WAYPORT_CONTROL_PORT", None)
    env_tray = _parse_int_env(effective_env, "WAYPORT_TRAY_PORT", None)
    if control_port is not None:
        resolved_ctrl = control_port
    elif env_ctrl is not None:
        resolved_ctrl = env_ctrl
    elif profile is not None and profile.control_port is not None:
        resolved_ctrl = profile.control_port
    else:
        resolved_ctrl = defaults.control_port

    if tray_port is not None:
        resolved_tray = tray_port
    elif env_tray is not None:
        resolved_tray = env_tray
    elif profile is not None and profile.tray_port is not None:
        resolved_tray = profile.tray_port
    else:
        resolved_tray = defaults.tray_port

    app_port_min = _validate_port("app_port_min", defaults.app_port_min)
    app_port_max = _validate_port("app_port_max", defaults.app_port_max)
    resolved_ctrl = _validate_port("control_port", resolved_ctrl)
    resolved_tray = _validate_port("tray_port", resolved_tray)

    if resolved_ctrl == resolved_tray:
        raise ConfigError(f"control_port and tray_port must differ, both are {resolved_ctrl}.")
    if app_port_min > app_port_max:
        raise ConfigError(
            f"app_port_min ({app_port_min}) must be <= app_port_max ({app_port_max})."
        )
    if app_port_min <= resolved_ctrl <= app_port_max:
        raise ConfigError(
            f"control_port ({resolved_ctrl}) must not fall inside the app port range "
            f"[{app_port_min}, {app_port_max}]."
        )
    if app_port_min <= resolved_tray <= app_port_max:
        raise ConfigError(
            f"tray_port ({resolved_tray}) must not fall inside the app port range "
            f"[{app_port_min}, {app_port_max}]."
        )

    if mimetypes is not None:
        resolved_mimetypes = normalize_mimetypes(mimetypes)
    elif env_mimetypes:
        resolved_mimetypes = normalize_mimetypes(env_mimetypes)
    elif profile is not None and profile.mimetypes is not None:
        resolved_mimetypes = normalize_mimetypes(profile.mimetypes)
    else:
        resolved_mimetypes = normalize_mimetypes(defaults.mimetypes)

    env_auto_start_tray = effective_env.get("WAYPORT_AUTO_START_TRAY", "")
    if auto_start_tray is not None:
        resolved_auto_start_tray = auto_start_tray
    elif env_auto_start_tray.strip() != "":
        resolved_auto_start_tray = _parse_bool_env(effective_env, "WAYPORT_AUTO_START_TRAY", True)
    elif profile is not None and profile.auto_start_tray is not None:
        resolved_auto_start_tray = profile.auto_start_tray
    else:
        resolved_auto_start_tray = defaults.auto_start_tray

    if profile is not None and profile.enable_portal_routing is not None:
        resolved_portal = profile.enable_portal_routing
    else:
        resolved_portal = defaults.enable_portal_routing

    if profile is not None and profile.enable_singleton_takeover is not None:
        resolved_singleton = profile.enable_singleton_takeover
    else:
        resolved_singleton = defaults.enable_singleton_takeover

    if profile is not None and profile.vulkan_use_lvp is not None:
        resolved_lvp = profile.vulkan_use_lvp
    else:
        resolved_lvp = defaults.vulkan_use_lvp

    if resolved_mode == "vsock":
        target_id = f"vsock:cid-{resolved_cid}:{resolved_ctrl}"
    else:
        target_id = f"{resolved_mode}:{raw_vm}"
    target_cache_key = f"{vm_slug}-{hashlib.sha256(target_id.encode('utf-8')).hexdigest()[:10]}"

    return RuntimeConfig(
        mode=resolved_mode,
        vm_target=raw_vm,
        vsock_cid=resolved_cid,
        vm_label=vm_label,
        vm_slug=vm_slug,
        compression=resolved_comp,
        no_gpu=resolved_no_gpu,
        mask_idle_inhibit=resolved_mask,
        vsock_control_port=resolved_ctrl,
        vsock_tray_port=resolved_tray,
        compression_explicit=compression_explicit,
        no_gpu_explicit=no_gpu_explicit,
        mask_legacy_waypipe_protocols=resolved_legacy_mask,
        debug=resolved_debug,
        app_port_min=app_port_min,
        app_port_max=app_port_max,
        mimetypes=resolved_mimetypes,
        profile_name=profile_name,
        explicit_config_path=explicit_config_path,
        target_id=target_id,
        target_cache_key=target_cache_key,
        auto_start_tray=resolved_auto_start_tray,
        badge_format=defaults.badge_format,
        enable_portal_routing=resolved_portal,
        enable_singleton_takeover=resolved_singleton,
        vulkan_use_lvp=resolved_lvp,
        guest_bin_dir=defaults.guest_bin_dir,
        guest_locale=defaults.guest_locale,
        ssh_connect_timeout=ssh_connect_timeout,
        ssh_extra_options=defaults.ssh_extra_options,
        chromium_binaries=defaults.chromium_binaries,
        chromium_extra_flags=defaults.chromium_extra_flags,
        electron_shm_nudge_apps=defaults.electron_shm_nudge_apps,
    )
