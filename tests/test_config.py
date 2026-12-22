# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for XDG paths, config.toml loading, and RuntimeConfig precedence."""

from __future__ import annotations

import hashlib
import re
import sys
from pathlib import Path

import msgspec.toml
import pytest

import wayport as wayport_pkg
from wayport import config as config_module
from wayport.config import (
    DefaultsConfig,
    FileConfig,
    build_runtime_config,
    load_config_file,
    render_default_config_toml,
    resolve_config_path,
    resolve_host_paths,
)
from wayport.constants import (
    CHROMIUM_BINARIES,
    CHROMIUM_EXTRA_FLAGS,
    ELECTRON_SHM_NUDGE_APPS,
    VMADDR_CID_ANY,
    VSOCK_APP_PORT_MAX,
    VSOCK_APP_PORT_MIN,
    VSOCK_CONTROL_PORT,
    VSOCK_TRAY_PORT,
    ConfigError,
)


def _base_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"HOME": str(tmp_path)}
    env.update(extra)
    return env


def _write_config(tmp_path: Path, text: str, name: str = "config.toml") -> Path:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _uncomment_defaults(template: str) -> str:
    out: list[str] = []
    in_defaults = False
    for line in template.splitlines():
        stripped = line.strip()
        bare = stripped.lstrip("#").strip()
        if stripped == "[defaults]":
            in_defaults = True
        elif stripped.startswith("[") or (stripped.startswith("#") and bare.startswith("[")):
            in_defaults = False
        if in_defaults and re.match(r"^#\s+[a-z_][a-z0-9_]*\s*=", stripped):
            out.append(stripped[1:].lstrip())
        else:
            out.append(line)
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------------------
# XDG path resolution
# ------------------------------------------------------------------------------


def test_resolve_host_paths_absolute_xdg_overrides():
    home = Path("/home/tester")
    env = {
        "XDG_CONFIG_HOME": "/xdg/config",
        "XDG_DATA_HOME": "/xdg/data",
        "XDG_CACHE_HOME": "/xdg/cache",
        "XDG_RUNTIME_DIR": "/xdg/run",
    }
    paths = resolve_host_paths(env=env, home=home, uid=1000)
    assert paths.config_dir == Path("/xdg/config/wayport")
    assert paths.config_file == Path("/xdg/config/wayport/config.toml")
    assert paths.apps_dir == Path("/xdg/data/applications")
    assert paths.icons_dir == Path("/xdg/data/icons/wayport")
    assert paths.cache_dir == Path("/xdg/cache/wayport")
    assert paths.tray_icons_dir == Path("/xdg/cache/wayport/tray-icons")
    assert paths.systemd_user_dir == Path("/xdg/config/systemd/user")
    assert paths.runtime_dir == Path("/xdg/run")


def test_resolve_host_paths_defaults_when_unset():
    home = Path("/home/tester")
    paths = resolve_host_paths(env={}, home=home, uid=1234)
    assert paths.config_dir == home / ".config" / "wayport"
    assert paths.config_file == home / ".config" / "wayport" / "config.toml"
    assert paths.apps_dir == home / ".local" / "share" / "applications"
    assert paths.icons_dir == home / ".local" / "share" / "icons" / "wayport"
    assert paths.cache_dir == home / ".cache" / "wayport"
    assert paths.tray_icons_dir == home / ".cache" / "wayport" / "tray-icons"
    assert paths.systemd_user_dir == home / ".config" / "systemd" / "user"
    assert paths.runtime_dir == Path("/run/user/1234")


def test_resolve_host_paths_ignores_empty_and_relative_xdg(tmp_path):
    home = tmp_path / "home"
    env = {
        "XDG_CONFIG_HOME": "",
        "XDG_DATA_HOME": "relative/data",
        "XDG_CACHE_HOME": "./cache",
        "XDG_RUNTIME_DIR": "relative/runtime",
    }
    paths = resolve_host_paths(env=env, home=home, uid=42)
    assert paths.config_dir == home / ".config" / "wayport"
    assert paths.apps_dir == home / ".local" / "share" / "applications"
    assert paths.icons_dir == home / ".local" / "share" / "icons" / "wayport"
    assert paths.cache_dir == home / ".cache" / "wayport"
    assert paths.tray_icons_dir == home / ".cache" / "wayport" / "tray-icons"
    assert paths.systemd_user_dir == home / ".config" / "systemd" / "user"
    assert paths.runtime_dir == Path("/run/user/42")


def test_resolve_host_paths_uses_env_home_when_home_not_passed(tmp_path):
    paths = resolve_host_paths(env={"HOME": str(tmp_path)}, uid=1000)
    assert paths.config_dir == tmp_path / ".config" / "wayport"
    assert paths.config_file == tmp_path / ".config" / "wayport" / "config.toml"


# ------------------------------------------------------------------------------
# config.toml loading and template round-trip
# ------------------------------------------------------------------------------


def test_load_config_file_missing_default_returns_defaults(tmp_path):
    cfg = load_config_file(env=_base_env(tmp_path))
    assert isinstance(cfg, FileConfig)
    assert cfg.defaults == DefaultsConfig()
    assert cfg.targets == {}


def test_load_config_file_missing_explicit_raises(tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(ConfigError, match="not found"):
        load_config_file(missing, env=_base_env(tmp_path))
    with pytest.raises(ConfigError, match="not found"):
        load_config_file(env=_base_env(tmp_path, WAYPORT_CONFIG=str(missing)))


def test_load_config_file_rejects_invalid_toml(tmp_path):
    path = _write_config(tmp_path, "[defaults\nmode = ", "broken.toml")
    with pytest.raises(ConfigError, match="Invalid config file") as excinfo:
        load_config_file(path, env=_base_env(tmp_path))
    assert str(path) in str(excinfo.value)


def test_load_config_file_rejects_unknown_fields(tmp_path):
    typo = _write_config(tmp_path, '[defaults]\nmod = "hybrid"\n', "typo.toml")
    with pytest.raises(ConfigError, match="Invalid config file"):
        load_config_file(typo, env=_base_env(tmp_path))

    bad_target = _write_config(
        tmp_path,
        '[targets.work]\ntarget = "u@h"\nunknown_key = true\n',
        "bad_target.toml",
    )
    with pytest.raises(ConfigError, match="Invalid config file"):
        load_config_file(bad_target, env=_base_env(tmp_path))


def test_load_config_file_rejects_wrong_field_types(tmp_path):
    path = _write_config(tmp_path, '[defaults]\ncontrol_port = "5000"\n', "types.toml")
    with pytest.raises(ConfigError, match="Invalid config file"):
        load_config_file(path, env=_base_env(tmp_path))


def test_render_default_config_toml_roundtrip_raw_and_uncommented(tmp_path):
    template = render_default_config_toml()
    assert "[defaults]" in template
    assert "[targets.work]" in template

    raw_cfg = msgspec.toml.decode(template.encode("utf-8"), type=FileConfig)
    assert raw_cfg.defaults == DefaultsConfig()
    assert raw_cfg.targets == {}

    uncommented_cfg = msgspec.toml.decode(
        _uncomment_defaults(template).encode("utf-8"), type=FileConfig
    )
    assert uncommented_cfg.defaults.mode == "hybrid"
    assert uncommented_cfg.defaults.target == ""
    assert uncommented_cfg.defaults.cid == 3
    assert uncommented_cfg.defaults.control_port == VSOCK_CONTROL_PORT
    assert uncommented_cfg.defaults.tray_port == VSOCK_TRAY_PORT
    assert uncommented_cfg.defaults.app_port_min == VSOCK_APP_PORT_MIN
    assert uncommented_cfg.defaults.app_port_max == VSOCK_APP_PORT_MAX
    assert uncommented_cfg.defaults.compression_vsock == "none"
    assert uncommented_cfg.defaults.compression_ssh == "lz4"
    assert uncommented_cfg.defaults.no_gpu_vsock is True
    assert uncommented_cfg.defaults.no_gpu_ssh is True
    assert uncommented_cfg.defaults.mimetypes == "none"
    assert uncommented_cfg.defaults.badge_format == "{name} [{vm}]"
    assert uncommented_cfg.defaults.auto_start_tray is True
    assert uncommented_cfg.defaults.enable_portal_routing is True
    assert uncommented_cfg.defaults.enable_singleton_takeover is True
    assert uncommented_cfg.defaults.vulkan_use_lvp is True
    assert uncommented_cfg.defaults.guest_bin_dir == "~/.local/bin"
    assert uncommented_cfg.defaults.guest_locale == "C.UTF-8"
    assert uncommented_cfg.defaults.mask_idle_inhibit is True
    assert uncommented_cfg.defaults.mask_legacy_waypipe_protocols is True
    assert uncommented_cfg.defaults.ssh_connect_timeout == 10
    assert uncommented_cfg.defaults.ssh_extra_options == ()
    assert uncommented_cfg.defaults.chromium_binaries == CHROMIUM_BINARIES
    assert uncommented_cfg.defaults.chromium_extra_flags == CHROMIUM_EXTRA_FLAGS
    assert uncommented_cfg.defaults.electron_shm_nudge_apps == ELECTRON_SHM_NUDGE_APPS
    assert uncommented_cfg.defaults.debug is False
    assert uncommented_cfg.targets == {}

    template_path = _write_config(tmp_path, template, "written.toml")
    loaded = load_config_file(template_path, env=_base_env(tmp_path))
    assert loaded.defaults == DefaultsConfig()


def test_config_path_resolution_precedence(tmp_path):
    home = tmp_path / "home"
    env_file = tmp_path / "env.toml"
    explicit = tmp_path / "explicit.toml"
    env = {"HOME": str(home), "WAYPORT_CONFIG": str(env_file)}

    assert resolve_config_path(env={"HOME": str(home)}) == home / ".config" / "wayport" / "config.toml"
    assert resolve_config_path(env=env) == env_file
    assert resolve_config_path(explicit, env=env) == explicit

    explicit.write_text('[defaults]\nmode = "ssh"\n', encoding="utf-8")
    env_file.write_text('[defaults]\nmode = "vsock"\n', encoding="utf-8")
    assert load_config_file(explicit, env=env).defaults.mode == "ssh"
    assert load_config_file(env=env).defaults.mode == "vsock"


# ------------------------------------------------------------------------------
# 5-level precedence
# ------------------------------------------------------------------------------

_PRECEDENCE_CONFIG = """
[defaults]
mode = "hybrid"
target = "default@host"
cid = 3
control_port = 5000
tray_port = 5001
compression_vsock = "lz4"
compression_ssh = "zstd"
no_gpu_vsock = false
no_gpu_ssh = false
mimetypes = "none"

[targets.work]
target = "work@vm.lan"
mode = "ssh"
cid = 4
label = "Work VM"
control_port = 5050
tray_port = 5051
compression = "zstd"
no_gpu = false
mimetypes = "schemes"
"""


def test_precedence_defaults_and_builtin(tmp_path):
    path = _write_config(tmp_path, _PRECEDENCE_CONFIG)
    env = _base_env(tmp_path)

    cfg = build_runtime_config(config_path=path, env=env)
    assert cfg.mode == "hybrid"
    assert cfg.vm_target == "default@host"
    assert cfg.vsock_cid == 3
    assert cfg.profile_name is None
    assert cfg.vm_label == "host"
    assert cfg.compression == "lz4"
    assert cfg.compression_explicit is False
    assert cfg.no_gpu is False
    assert cfg.no_gpu_explicit is False
    assert cfg.mimetypes == "none"
    assert cfg.vsock_control_port == 5000
    assert cfg.vsock_tray_port == 5001

    # Built-in level when no config file exists at all.
    builtin = build_runtime_config(vm_target="alice@host", env=env)
    assert builtin.mode == "hybrid"
    assert builtin.compression == "none"
    assert builtin.compression_explicit is False
    assert builtin.no_gpu is True
    assert builtin.no_gpu_explicit is False
    assert builtin.mimetypes == "none"
    assert builtin.vsock_control_port == VSOCK_CONTROL_PORT
    assert builtin.vsock_tray_port == VSOCK_TRAY_PORT
    assert builtin.app_port_min == VSOCK_APP_PORT_MIN
    assert builtin.app_port_max == VSOCK_APP_PORT_MAX

    ssh_builtin = build_runtime_config(mode="ssh", vm_target="alice@host", env=env)
    assert ssh_builtin.compression == "lz4"
    assert ssh_builtin.no_gpu is True


def test_precedence_profile_over_defaults(tmp_path):
    path = _write_config(tmp_path, _PRECEDENCE_CONFIG)
    cfg = build_runtime_config(vm_target="work", config_path=path, env=_base_env(tmp_path))
    assert cfg.profile_name == "work"
    assert cfg.vm_target == "work@vm.lan"
    assert cfg.mode == "ssh"
    assert cfg.vsock_cid == 4
    assert cfg.vm_label == "Work VM"
    assert cfg.vsock_control_port == 5050
    assert cfg.vsock_tray_port == 5051
    assert cfg.compression == "zstd"
    assert cfg.compression_explicit is True
    assert cfg.no_gpu is False
    assert cfg.no_gpu_explicit is True
    assert cfg.mimetypes == "schemes"


def test_precedence_env_over_profile(tmp_path):
    path = _write_config(tmp_path, _PRECEDENCE_CONFIG)
    env = _base_env(
        tmp_path,
        WAYPORT_TARGET="work",
        WAYPORT_MODE="hybrid",
        WAYPORT_COMPRESSION="none",
        WAYPORT_NO_GPU="1",
        WAYPORT_CONTROL_PORT="5060",
        WAYPORT_TRAY_PORT="5061",
        WAYPORT_MIMETYPES="all",
    )
    cfg = build_runtime_config(config_path=path, env=env)
    assert cfg.profile_name == "work"
    assert cfg.vm_target == "work@vm.lan"
    assert cfg.mode == "hybrid"
    assert cfg.compression == "none"
    assert cfg.compression_explicit is True
    assert cfg.no_gpu is True
    assert cfg.no_gpu_explicit is True
    assert cfg.vsock_control_port == 5060
    assert cfg.vsock_tray_port == 5061
    assert cfg.mimetypes == "all"


def test_precedence_cli_over_env(tmp_path):
    path = _write_config(tmp_path, _PRECEDENCE_CONFIG)
    env = _base_env(
        tmp_path,
        WAYPORT_TARGET="work",
        WAYPORT_MODE="hybrid",
        WAYPORT_COMPRESSION="none",
        WAYPORT_NO_GPU="1",
        WAYPORT_CONTROL_PORT="5060",
        WAYPORT_TRAY_PORT="5061",
        WAYPORT_MIMETYPES="all",
    )
    cfg = build_runtime_config(
        vm_target="work",
        mode="ssh",
        compression="lz4",
        no_gpu=False,
        control_port=5070,
        tray_port=5071,
        mimetypes="custom-schemes",
        config_path=path,
        env=env,
    )
    assert cfg.mode == "ssh"
    assert cfg.compression == "lz4"
    assert cfg.compression_explicit is True
    assert cfg.no_gpu is False
    assert cfg.no_gpu_explicit is True
    assert cfg.vsock_control_port == 5070
    assert cfg.vsock_tray_port == 5071
    assert cfg.mimetypes == "custom-schemes"


def test_profile_target_and_label_defaults(tmp_path):
    path = _write_config(
        tmp_path,
        """
[targets.labelled]
mode = "vsock"
cid = 5
label = "Lab VM"
target = "ignored-label-source@vm"

[targets.cidonly]
mode = "vsock"
cid = 6

[targets.inferred]
cid = 7
""",
    )
    env = _base_env(tmp_path)

    cfg = build_runtime_config(vm_target="labelled", config_path=path, env=env)
    assert cfg.profile_name == "labelled"
    assert cfg.vm_label == "Lab VM"
    assert cfg.vm_slug == "Lab-VM"
    assert cfg.vm_target == "ignored-label-source@vm"

    cfg2 = build_runtime_config(vm_target="cidonly", config_path=path, env=env)
    assert cfg2.profile_name == "cidonly"
    assert cfg2.mode == "vsock"
    assert cfg2.vsock_cid == 6
    assert cfg2.vm_target == "vsock://6"
    assert cfg2.vm_label == "cidonly"

    cfg3 = build_runtime_config(vm_target="inferred", config_path=path, env=env)
    assert cfg3.profile_name == "inferred"
    assert cfg3.mode == "vsock"
    assert cfg3.vsock_cid == 7
    assert cfg3.vm_target == "vsock://7"
    assert cfg3.vm_label == "inferred"


# ------------------------------------------------------------------------------
# Explicit flag tracking in cli_target_args()
# ------------------------------------------------------------------------------


def test_cli_target_args_tracks_cli_compression_and_no_gpu(tmp_path):
    cfg = build_runtime_config(
        mode="hybrid",
        vm_target="u@h",
        compression="zstd",
        no_gpu=False,
        env=_base_env(tmp_path),
    )
    assert cfg.compression_explicit is True
    assert cfg.no_gpu_explicit is True
    args = cfg.cli_target_args()
    assert args[:2] == ["--mode", "hybrid"]
    assert "--compression" in args
    assert args[args.index("--compression") + 1] == "zstd"
    assert "--gpu" in args
    assert "--no-gpu" not in args


def test_cli_target_args_tracks_env_compression_and_no_gpu(tmp_path):
    env = _base_env(tmp_path, WAYPORT_COMPRESSION="zstd", WAYPORT_NO_GPU="0")
    cfg = build_runtime_config(mode="hybrid", vm_target="u@h", env=env)
    assert cfg.compression == "zstd"
    assert cfg.compression_explicit is True
    assert cfg.no_gpu is False
    assert cfg.no_gpu_explicit is True
    args = cfg.cli_target_args()
    assert "--compression" in args
    assert args[args.index("--compression") + 1] == "zstd"
    assert "--gpu" in args

    env_no_gpu = _base_env(tmp_path, WAYPORT_NO_GPU="1")
    cfg_no_gpu = build_runtime_config(mode="hybrid", vm_target="u@h", env=env_no_gpu)
    assert cfg_no_gpu.no_gpu is True
    assert cfg_no_gpu.no_gpu_explicit is True
    assert "--no-gpu" in cfg_no_gpu.cli_target_args()


def test_cli_target_args_tracks_profile_compression_and_no_gpu(tmp_path):
    path = _write_config(tmp_path, _PRECEDENCE_CONFIG)
    cfg = build_runtime_config(vm_target="work", config_path=path, env=_base_env(tmp_path))
    args = cfg.cli_target_args()
    assert "--compression" in args
    assert args[args.index("--compression") + 1] == "zstd"
    assert "--gpu" in args


def test_cli_target_args_omits_defaults_only_compression_and_gpu(tmp_path):
    path = _write_config(tmp_path, _PRECEDENCE_CONFIG)
    cfg = build_runtime_config(config_path=path, env=_base_env(tmp_path))
    args = cfg.cli_target_args()
    assert "--compression" not in args
    assert "--gpu" not in args
    assert "--no-gpu" not in args


# ------------------------------------------------------------------------------
# Port and CID validation
# ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"control_port": 0},
        {"control_port": 65536},
        {"tray_port": 0},
        {"tray_port": 65536},
        {"control_port": 5001, "tray_port": 5001},
        {"control_port": 5100},
        {"tray_port": 5100},
        {"control_port": 5999},
        {"tray_port": 5999},
    ],
)
def test_port_validation_rejects_invalid_values(tmp_path, kwargs):
    with pytest.raises(ConfigError):
        build_runtime_config(mode="hybrid", vm_target="u@h", env=_base_env(tmp_path), **kwargs)


def test_port_validation_rejects_inverted_app_range(tmp_path):
    path = _write_config(tmp_path, "[defaults]\napp_port_min = 6000\napp_port_max = 5000\n")
    with pytest.raises(ConfigError, match="app_port_min"):
        build_runtime_config(
            mode="hybrid", vm_target="u@h", config_path=path, env=_base_env(tmp_path)
        )


def test_port_validation_rejects_config_port_zero(tmp_path):
    path = _write_config(tmp_path, "[defaults]\ncontrol_port = 0\n")
    with pytest.raises(ConfigError, match="control_port"):
        build_runtime_config(
            mode="hybrid", vm_target="u@h", config_path=path, env=_base_env(tmp_path)
        )


@pytest.mark.parametrize("mode", ["hybrid", "vsock", "ssh"])
@pytest.mark.parametrize("cid", [0, 1, 2, VMADDR_CID_ANY, VMADDR_CID_ANY + 1])
def test_cid_validation_rejects_out_of_range_across_all_modes(tmp_path, mode, cid):
    kwargs: dict[str, object] = {"mode": mode, "vsock_cid": cid}
    if mode != "vsock":
        kwargs["vm_target"] = "u@h"
    with pytest.raises(ConfigError):
        build_runtime_config(env=_base_env(tmp_path), **kwargs)


def test_cid_validation_legacy_messages_and_valid_cid(tmp_path):
    env = _base_env(tmp_path)
    with pytest.raises(ConfigError, match="CID must be >= 3"):
        build_runtime_config(mode="vsock", vsock_cid=2, env=env)
    with pytest.raises(ConfigError, match="requires a guest CID"):
        build_runtime_config(mode="vsock", vm_target="my-vm", env=env)

    for mode in ("hybrid", "vsock", "ssh"):
        cfg = build_runtime_config(mode=mode, vm_target="u@h", vsock_cid=3, env=env)
        assert cfg.vsock_cid == 3


def test_vsock_uri_cid_and_numeric_target_inference(tmp_path):
    env = _base_env(tmp_path)
    cfg_uri = build_runtime_config(vm_target="vsock://7", env=env)
    assert cfg_uri.mode == "vsock"
    assert cfg_uri.vsock_cid == 7
    assert cfg_uri.vm_label == "cid-7"

    cfg_cid = build_runtime_config(vm_target="cid:8", env=env)
    assert cfg_cid.mode == "vsock"
    assert cfg_cid.vsock_cid == 8
    assert cfg_cid.vm_label == "cid-8"

    cfg_num = build_runtime_config(mode="vsock", vm_target="9", env=env)
    assert cfg_num.vsock_cid == 9
    assert cfg_num.vm_label == "cid-9"

    cfg_alias = build_runtime_config(mode="socket", vsock_cid=4, env=env)
    assert cfg_alias.mode == "vsock"
    assert cfg_alias.vsock_cid == 4
    assert cfg_alias.vm_label == "cid-4"


# ------------------------------------------------------------------------------
# Collision-free target identity and constants
# ------------------------------------------------------------------------------


def test_target_identity_distinguishes_users_and_hosts(tmp_path):
    env = _base_env(tmp_path)
    alice = build_runtime_config(mode="hybrid", vm_target="alice@vm", env=env)
    bob = build_runtime_config(mode="hybrid", vm_target="bob@vm", env=env)

    assert alice.vm_label == "vm"
    assert bob.vm_label == "vm"
    assert alice.vm_slug == "vm"
    assert bob.vm_slug == "vm"
    assert alice.target_id == "hybrid:alice@vm"
    assert bob.target_id == "hybrid:bob@vm"
    assert alice.target_id != bob.target_id
    assert alice.target_cache_key != bob.target_cache_key
    expected = f"{alice.vm_slug}-{hashlib.sha256(alice.target_id.encode()).hexdigest()[:10]}"
    assert alice.target_cache_key == expected


def test_target_identity_distinguishes_prefix_hosts_and_modes(tmp_path):
    env = _base_env(tmp_path)
    debian = build_runtime_config(mode="hybrid", vm_target="debian", env=env)
    debian_testing = build_runtime_config(mode="hybrid", vm_target="debian-testing", env=env)
    ssh_debian = build_runtime_config(mode="ssh", vm_target="debian", env=env)

    assert debian.target_id == "hybrid:debian"
    assert debian_testing.target_id == "hybrid:debian-testing"
    assert ssh_debian.target_id == "ssh:debian"
    assert debian.target_cache_key != debian_testing.target_cache_key
    assert debian.target_cache_key != ssh_debian.target_cache_key


def test_vsock_target_identity_includes_cid_and_control_port(tmp_path):
    env = _base_env(tmp_path)
    v1 = build_runtime_config(mode="vsock", vsock_cid=3, env=env)
    v2 = build_runtime_config(mode="vsock", vsock_cid=3, control_port=5050, env=env)
    v3 = build_runtime_config(mode="vsock", vsock_cid=4, env=env)

    assert v1.target_id == "vsock:cid-3:5000"
    assert v2.target_id == "vsock:cid-3:5050"
    assert v3.target_id == "vsock:cid-4:5000"
    assert len({v1.target_cache_key, v2.target_cache_key, v3.target_cache_key}) == 3


def test_claude_cli_removed_from_chromium_binaries():
    assert "claude" not in CHROMIUM_BINARIES
    assert "claude-desktop" in CHROMIUM_BINARIES


# ------------------------------------------------------------------------------
# Round 2 review regressions (R1-1, R1-2, R1-4, R1-5, R1-6)
# ------------------------------------------------------------------------------


def test_runtime_config_explicit_config_path_precedence(tmp_path):
    cfg_path = _write_config(tmp_path, '[defaults]\nmode = "hybrid"\n')
    env = _base_env(tmp_path)
    resolved = str(cfg_path.expanduser().resolve())

    cfg_explicit = build_runtime_config(
        mode="hybrid", vm_target="u@h", config_path=cfg_path, env=env
    )
    assert cfg_explicit.explicit_config_path == resolved

    cfg_env = build_runtime_config(
        mode="hybrid",
        vm_target="u@h",
        env=_base_env(tmp_path, WAYPORT_CONFIG=str(cfg_path)),
    )
    assert cfg_env.explicit_config_path == resolved

    cfg_default = build_runtime_config(mode="hybrid", vm_target="u@h", env=env)
    assert cfg_default.explicit_config_path is None


def test_cli_target_args_emits_profile_identity_and_config_path(tmp_path):
    cfg_path = _write_config(
        tmp_path,
        """
[targets.work]
target = "alice@192.168.122.50"
mode = "hybrid"
cid = 6
label = "Work VM"
enable_portal_routing = false
enable_singleton_takeover = false
vulkan_use_lvp = false
auto_start_tray = false
""",
    )
    cfg = build_runtime_config(vm_target="work", config_path=cfg_path, env=_base_env(tmp_path))
    args = cfg.cli_target_args()
    assert args == [
        "--config",
        str(cfg_path.expanduser().resolve()),
        "--mode",
        "hybrid",
        "--target",
        "work",
        "--cid",
        "6",
    ]
    assert "--compression" not in args
    assert "--no-gpu" not in args
    assert "--gpu" not in args


def test_cli_target_args_emits_cid_for_hybrid_and_ssh(tmp_path):
    env = _base_env(tmp_path)
    hybrid = build_runtime_config(mode="hybrid", vm_target="alice@vm", vsock_cid=6, env=env)
    args = hybrid.cli_target_args()
    assert args[args.index("--target") + 1] == "alice@vm"
    assert args[args.index("--cid") + 1] == "6"

    ssh = build_runtime_config(mode="ssh", vm_target="alice@vm", vsock_cid=7, env=env)
    ssh_args = ssh.cli_target_args()
    assert ssh_args[ssh_args.index("--target") + 1] == "alice@vm"
    assert ssh_args[ssh_args.index("--cid") + 1] == "7"


def test_cli_target_args_vsock_custom_label_and_profile(tmp_path):
    env = _base_env(tmp_path)
    cfg = build_runtime_config(mode="vsock", vsock_cid=3, vm_target="dev-vm", env=env)
    assert cfg.cli_target_args()[:6] == ["--mode", "vsock", "--cid", "3", "--target", "dev-vm"]

    cfg_path = _write_config(
        tmp_path,
        """
[targets.lab]
mode = "vsock"
cid = 5
label = "Lab VM"
""",
        "profiles.toml",
    )
    prof = build_runtime_config(vm_target="lab", config_path=cfg_path, env=env)
    assert prof.cli_target_args()[:8] == [
        "--config",
        str(cfg_path.expanduser().resolve()),
        "--mode",
        "vsock",
        "--target",
        "lab",
        "--cid",
        "5",
    ]


def test_auto_start_tray_five_level_hierarchy(tmp_path):
    cfg_path = _write_config(
        tmp_path,
        """
[defaults]
auto_start_tray = false

[targets.work]
target = "u@h"
auto_start_tray = true
""",
    )
    env = _base_env(tmp_path)

    defaults_cfg = build_runtime_config(
        mode="hybrid", vm_target="u@other", config_path=cfg_path, env=env
    )
    assert defaults_cfg.auto_start_tray is False

    profile_cfg = build_runtime_config(vm_target="work", config_path=cfg_path, env=env)
    assert profile_cfg.auto_start_tray is True

    env_off = _base_env(tmp_path, WAYPORT_AUTO_START_TRAY="0")
    env_cfg = build_runtime_config(vm_target="work", config_path=cfg_path, env=env_off)
    assert env_cfg.auto_start_tray is False

    env_blank = _base_env(tmp_path, WAYPORT_AUTO_START_TRAY="   ")
    blank_cfg = build_runtime_config(vm_target="work", config_path=cfg_path, env=env_blank)
    assert blank_cfg.auto_start_tray is True

    cli_cfg = build_runtime_config(
        vm_target="work",
        auto_start_tray=True,
        config_path=cfg_path,
        env=env_off,
    )
    assert cli_cfg.auto_start_tray is True


@pytest.mark.parametrize(
    "target",
    [
        "vsock://abc",
        "vsock://",
        "vsock://   ",
        "vsock:// 7",
        "vsock://7x",
        "vsock://1_0",
        "cid:abc",
        "cid:",
        "cid:foo",
        "CID:foo",
        "VSOCK://abc",
    ],
)
def test_malformed_vsock_target_uri_raises_config_error(tmp_path, target):
    with pytest.raises(ConfigError, match="Invalid VSOCK target URI"):
        build_runtime_config(vm_target=target, env=_base_env(tmp_path))


@pytest.mark.parametrize(
    "target",
    ["vsock://-1", "vsock://0", "vsock://2", "cid:-1", "cid:2", "CID:2", "VSOCK://-1"],
)
def test_reserved_vsock_uri_cid_raises_cid_range_error(tmp_path, target):
    with pytest.raises(ConfigError, match="CID must be >= 3"):
        build_runtime_config(vm_target=target, env=_base_env(tmp_path))


def test_malformed_vsock_uri_rejected_from_all_config_sources(tmp_path):
    with pytest.raises(ConfigError, match="Invalid VSOCK target URI"):
        build_runtime_config(
            env=_base_env(tmp_path, WAYPORT_TARGET="vsock://abc")
        )

    defaults_path = _write_config(
        tmp_path, '[defaults]\ntarget = "cid:abc"\n', "defaults_bad.toml"
    )
    with pytest.raises(ConfigError, match="Invalid VSOCK target URI"):
        build_runtime_config(config_path=defaults_path, env=_base_env(tmp_path))

    profile_path = _write_config(
        tmp_path, '[targets.work]\ntarget = "vsock://abc"\n', "profile_bad.toml"
    )
    with pytest.raises(ConfigError, match="Invalid VSOCK target URI"):
        build_runtime_config(
            vm_target="work", config_path=profile_path, env=_base_env(tmp_path)
        )

    neg_path = _write_config(
        tmp_path, '[targets.work]\ntarget = "vsock://-1"\n', "profile_neg.toml"
    )
    with pytest.raises(ConfigError, match="CID must be >= 3"):
        build_runtime_config(
            vm_target="work", config_path=neg_path, env=_base_env(tmp_path)
        )


def test_uppercase_vsock_scheme_is_parsed(tmp_path):
    cfg = build_runtime_config(vm_target="VSOCK://7", env=_base_env(tmp_path))
    assert cfg.mode == "vsock"
    assert cfg.vsock_cid == 7
    assert cfg.vm_label == "cid-7"

    cfg_cid = build_runtime_config(vm_target="CID:8", env=_base_env(tmp_path))
    assert cfg_cid.mode == "vsock"
    assert cfg_cid.vsock_cid == 8
    assert cfg_cid.vm_label == "cid-8"


@pytest.mark.parametrize(
    ("env_extra", "kwargs"),
    [
        ({"WAYPORT_MODE": "vsock", "WAYPORT_TARGET": "-1"}, {}),
        ({}, {"mode": "vsock", "vm_target": "-1"}),
    ],
)
def test_negative_numeric_vsock_target_raises_cid_range(tmp_path, env_extra, kwargs):
    with pytest.raises(ConfigError, match="CID must be >= 3"):
        build_runtime_config(env=_base_env(tmp_path, **env_extra), **kwargs)


def test_empty_wayport_no_gpu_is_treated_as_unset(tmp_path):
    cfg_path = _write_config(
        tmp_path,
        """
[targets.work]
target = "u@h"
no_gpu = false
""",
    )
    env_profile = _base_env(tmp_path, WAYPORT_TARGET="work", WAYPORT_NO_GPU="")
    cfg = build_runtime_config(config_path=cfg_path, env=env_profile)
    assert cfg.no_gpu is False
    assert cfg.no_gpu_explicit is True

    env_blank = _base_env(tmp_path, WAYPORT_TARGET="work", WAYPORT_NO_GPU="   ")
    blank_cfg = build_runtime_config(config_path=cfg_path, env=env_blank)
    assert blank_cfg.no_gpu is False

    cfg_default = build_runtime_config(
        mode="hybrid", vm_target="u@h", env=_base_env(tmp_path, WAYPORT_NO_GPU="")
    )
    assert cfg_default.no_gpu is True
    assert cfg_default.no_gpu_explicit is False


@pytest.mark.parametrize("false_value", ["0", "false", "no", "off", "FALSE", " Off "])
def test_boolean_env_false_values(tmp_path, false_value):
    cfg = build_runtime_config(
        mode="hybrid",
        vm_target="u@h",
        env=_base_env(tmp_path, WAYPORT_NO_GPU=false_value),
    )
    assert cfg.no_gpu is False
    assert cfg.no_gpu_explicit is True


@pytest.mark.parametrize("true_value", ["1", "true", "yes", "on", "TRUE"])
def test_boolean_env_true_values(tmp_path, true_value):
    cfg = build_runtime_config(
        mode="hybrid",
        vm_target="u@h",
        env=_base_env(tmp_path, WAYPORT_DEBUG=true_value),
    )
    assert cfg.debug is True


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("WAYPORT_NO_GPU", "maybe"),
        ("WAYPORT_DEBUG", "2"),
        ("WAYPORT_MASK_IDLE_INHIBIT", "sometimes"),
        ("WAYPORT_MASK_LEGACY_WAYPIPE_PROTOCOLS", "nope"),
        ("WAYPORT_AUTO_START_TRAY", "perhaps"),
    ],
)
def test_invalid_boolean_env_raises_config_error(tmp_path, var, value):
    with pytest.raises(
        ConfigError,
        match=r"must be a boolean \(1/0/true/false/yes/no/on/off\)",
    ):
        build_runtime_config(
            mode="hybrid",
            vm_target="u@h",
            env=_base_env(tmp_path, **{var: value}),
        )


@pytest.mark.parametrize("value", [0, -1, -100])
def test_ssh_connect_timeout_must_be_positive_int(tmp_path, value):
    path = _write_config(tmp_path, f"[defaults]\nssh_connect_timeout = {value}\n")
    with pytest.raises(ConfigError, match="ssh_connect_timeout"):
        build_runtime_config(
            mode="hybrid",
            vm_target="u@h",
            config_path=path,
            env=_base_env(tmp_path),
        )


def test_ssh_connect_timeout_rejects_bool_from_loader(monkeypatch, tmp_path):
    bad = FileConfig(defaults=DefaultsConfig(ssh_connect_timeout=True))
    monkeypatch.setattr(config_module, "load_config_file", lambda *a, **k: bad)
    with pytest.raises(ConfigError, match="ssh_connect_timeout"):
        build_runtime_config(mode="hybrid", vm_target="u@h", env=_base_env(tmp_path))


def _stream_sha256_12(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()[:12]


def test_build_id_embedded_override(monkeypatch):
    monkeypatch.setattr(wayport_pkg, "_EMBEDDED_BUILD_ID", "cafebabe1234")
    monkeypatch.setattr(wayport_pkg, "_CACHED_BUILD_ID", None)
    assert wayport_pkg.get_build_id() == "cafebabe1234"


def test_build_id_falls_back_to_executable_hash_without_sources(monkeypatch, tmp_path):
    fake_pkg = tmp_path / "compiled_pkg"
    fake_pkg.mkdir()
    monkeypatch.setattr(wayport_pkg, "__file__", str(fake_pkg / "__init__.py"))
    monkeypatch.setattr(wayport_pkg, "_EMBEDDED_BUILD_ID", None)
    monkeypatch.setattr(wayport_pkg, "_CACHED_BUILD_ID", None)

    expected = _stream_sha256_12(Path(sys.executable).resolve())
    build_id = wayport_pkg.get_build_id()
    assert build_id == expected
    assert build_id != "e3b0c44298fc"
    assert len(build_id) == 12


def test_build_id_compiled_runtime_hashes_executable(monkeypatch, tmp_path):
    fake_pkg = tmp_path / "compiled_with_sources"
    fake_pkg.mkdir()
    (fake_pkg / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(wayport_pkg, "__file__", str(fake_pkg / "__init__.py"))
    monkeypatch.setattr(wayport_pkg, "__compiled__", True, raising=False)
    monkeypatch.setattr(wayport_pkg, "_EMBEDDED_BUILD_ID", None)
    monkeypatch.setattr(wayport_pkg, "_CACHED_BUILD_ID", None)
    monkeypatch.setattr(sys, "argv", [])

    expected = _stream_sha256_12(Path(sys.executable).resolve())
    assert wayport_pkg.get_build_id() == expected


def test_build_id_falls_back_to_version_when_executable_unreadable(monkeypatch, tmp_path):
    fake_pkg = tmp_path / "compiled_unreadable"
    fake_pkg.mkdir()
    monkeypatch.setattr(wayport_pkg, "__file__", str(fake_pkg / "__init__.py"))
    monkeypatch.setattr(wayport_pkg, "_EMBEDDED_BUILD_ID", None)
    monkeypatch.setattr(wayport_pkg, "_CACHED_BUILD_ID", None)
    monkeypatch.setattr(wayport_pkg.sys, "executable", str(tmp_path / "missing-binary"))

    expected = hashlib.sha256(wayport_pkg.__version__.encode("utf-8")).hexdigest()[:12]
    assert wayport_pkg.get_build_id() == expected


def test_build_id_source_tree_is_deterministic(monkeypatch):
    monkeypatch.setattr(wayport_pkg, "_EMBEDDED_BUILD_ID", None)
    monkeypatch.setattr(wayport_pkg, "_CACHED_BUILD_ID", None)
    first = wayport_pkg.get_build_id()
    monkeypatch.setattr(wayport_pkg, "_CACHED_BUILD_ID", None)
    second = wayport_pkg.get_build_id()
    assert first == second
    assert len(first) == 12
    assert first != "e3b0c44298fc"
