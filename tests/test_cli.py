# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the symmetric CLI parser, POSIX run stopping, config commands, and guest parsing."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from wayport import cli
from wayport.config import RuntimeConfig, build_runtime_config, load_config_file
from wayport.constants import VALID_MIMETYPES_POLICIES, ConfigError, TransportError
from wayport.guest import daemon as guest_daemon
from wayport.guest import tray_agent as guest_tray_agent
from wayport.guest import wrapper as guest_wrapper
from wayport.host import doctor as host_doctor
from wayport.host import exporter as host_exporter
from wayport.host import runner as host_runner
from wayport.host import tray_daemon as host_tray_daemon

_WAYPORT_ENV_VARS = (
    "WAYPORT_MODE",
    "WAYPORT_TARGET",
    "WAYPORT_CID",
    "WAYPORT_COMPRESSION",
    "WAYPORT_NO_GPU",
    "WAYPORT_MIMETYPES",
    "WAYPORT_DEBUG",
    "WAYPORT_CONTROL_PORT",
    "WAYPORT_TRAY_PORT",
    "WAYPORT_MASK_IDLE_INHIBIT",
    "WAYPORT_MASK_LEGACY_WAYPIPE_PROTOCOLS",
    "WAYPORT_CONFIG",
)


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch, tmp_path):
    for var in _WAYPORT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))


def _default_config_path(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".config" / "wayport" / "config.toml"


def _parser():
    return cli.build_arg_parser()


# ------------------------------------------------------------------------------
# Common flags before/after subcommand and override precedence
# ------------------------------------------------------------------------------


def test_common_flags_before_and_after_subcommand():
    parser = _parser()
    args = parser.parse_args(["-t", "before@host", "list", "-t", "after@host"])
    assert args.command == "list"
    assert args.target == "after@host"

    args = parser.parse_args(["--mode", "vsock", "--cid", "4", "doctor", "--mode", "ssh"])
    assert args.command == "doctor"
    assert args.mode == "ssh"
    assert args.cid == 4

    args = parser.parse_args(["-c", "none", "list", "-c", "zstd"])
    assert args.compression == "zstd"

    args = parser.parse_args(["--no-gpu", "list", "--gpu"])
    assert args.no_gpu is False
    args = parser.parse_args(["--gpu", "list", "--no-gpu"])
    assert args.no_gpu is True

    args = parser.parse_args(
        [
            "--control-port",
            "5050",
            "--tray-port",
            "5051",
            "--debug",
            "list",
            "--control-port",
            "5060",
            "--tray-port",
            "5061",
        ]
    )
    assert args.control_port == 5060
    assert args.tray_port == 5061
    assert args.debug is True

    args = parser.parse_args(["list"])
    assert args.debug is None
    assert args.mode is None
    assert args.target is None
    assert args.no_gpu is None

    args = parser.parse_args(
        ["--config", "/tmp/a.toml", "config", "path", "--config", "/tmp/b.toml"]
    )
    assert args.command == "config"
    assert args.config_command == "path"
    assert args.config == "/tmp/b.toml"


@pytest.mark.parametrize(
    "argv",
    [
        ["list", "-t", "u@h"],
        ["export", "-t", "u@h", "firefox"],
        ["remove", "-t", "u@h", "--all"],
        ["tray-daemon", "-t", "u@h"],
        ["install-guest", "-t", "u@h"],
        ["doctor", "-t", "u@h"],
    ],
)
def test_common_flags_after_each_host_subcommand(argv):
    args = _parser().parse_args(argv)
    assert args.target == "u@h"


# ------------------------------------------------------------------------------
# POSIX option stopping for `run` and `guest wrapper`
# ------------------------------------------------------------------------------


def test_run_posix_option_stopping_required_examples():
    parser = _parser()

    args = parser.parse_args(["-t", "u@h", "run", "--no-tray", "firefox", "--private-window"])
    assert args.target == "u@h"
    assert args.no_tray is True
    assert args.cmd == ["firefox", "--private-window"]

    args = parser.parse_args(
        ["run", "-t", "u@h", "-c", "zstd", "--", "firefox", "-c", "prof", "--mode=app"]
    )
    assert args.target == "u@h"
    assert args.compression == "zstd"
    assert args.no_tray is False
    assert args.cmd == ["firefox", "-c", "prof", "--mode=app"]

    args = parser.parse_args(
        [
            "--mode",
            "ssh",
            "-t",
            "u@h",
            "run",
            "google-chrome",
            "--incognito",
            "--mode=app",
            "--debug",
            "-t",
            "other",
            "--help",
        ]
    )
    assert args.mode == "ssh"
    assert args.target == "u@h"
    assert not args.debug
    assert not args.no_gpu
    assert args.cmd == [
        "google-chrome",
        "--incognito",
        "--mode=app",
        "--debug",
        "-t",
        "other",
        "--help",
    ]

    args = parser.parse_args(["run", "-t", "work", "--no-tray", "firefox"])
    assert args.target == "work"
    assert args.no_tray is True
    assert args.cmd == ["firefox"]


def test_run_posix_stops_for_all_guest_flag_lookalikes():
    parser = _parser()
    args = parser.parse_args(
        [
            "run",
            "--no-tray",
            "firefox",
            "--mode=app",
            "--mode",
            "app",
            "--debug",
            "-t",
            "other",
            "-c",
            "prof",
            "--help",
            "-h",
            "-v",
            "--version",
        ]
    )
    assert args.no_tray is True
    assert args.mode is None
    assert args.target is None
    assert args.compression is None
    assert not args.debug
    assert args.cmd == [
        "firefox",
        "--mode=app",
        "--mode",
        "app",
        "--debug",
        "-t",
        "other",
        "-c",
        "prof",
        "--help",
        "-h",
        "-v",
        "--version",
    ]


def test_run_separator_handling_preserves_guest_args_only():
    parser = _parser()
    args = parser.parse_args(
        ["run", "--", "--mode=app", "--debug", "-t", "other", "--help", "--version"]
    )
    assert args.cmd == ["--mode=app", "--debug", "-t", "other", "--help", "--version"]

    args = parser.parse_args(["run", "firefox", "--", "arg", "--debug"])
    assert args.cmd == ["firefox", "--", "arg", "--debug"]

    args = parser.parse_args(["run", "--no-tray", "--", "firefox", "-c", "prof"])
    assert args.no_tray is True
    assert args.cmd == ["firefox", "-c", "prof"]

    args = parser.parse_args(["run", "firefox", "--mode", "app", "-c", "prof", "-t", "other"])
    assert args.cmd == ["firefox", "--mode", "app", "-c", "prof", "-t", "other"]


# ------------------------------------------------------------------------------
# export --mimetypes
# ------------------------------------------------------------------------------


@pytest.mark.parametrize("policy", VALID_MIMETYPES_POLICIES)
def test_export_mimetypes_accepts_valid_choices(policy):
    parser = _parser()
    args = parser.parse_args(["export", "--mimetypes", policy, "firefox", "gimp"])
    assert args.command == "export"
    assert args.mimetypes == policy
    assert args.apps == ["firefox", "gimp"]


def test_export_mimetypes_default_and_invalid_choice():
    parser = _parser()
    args = parser.parse_args(["export", "firefox"])
    assert args.mimetypes is None

    args = parser.parse_args(["export", "firefox", "--mimetypes", "all"])
    assert args.mimetypes == "all"
    assert args.apps == ["firefox"]

    with pytest.raises(SystemExit):
        parser.parse_args(["export", "--mimetypes", "bogus", "firefox"])

    with pytest.raises(SystemExit):
        parser.parse_args(["export"])


# ------------------------------------------------------------------------------
# `config` subcommands end-to-end
# ------------------------------------------------------------------------------


def test_config_path_command(tmp_path, monkeypatch, capsys):
    rc = cli.main(["config", "path"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(_default_config_path(tmp_path))

    custom = tmp_path / "custom.toml"
    rc = cli.main(["config", "path", "--config", str(custom)])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(custom)

    rc = cli.main(["--config", str(custom), "config", "path"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(custom)

    env_path = tmp_path / "env-config.toml"
    monkeypatch.setenv("WAYPORT_CONFIG", str(env_path))
    rc = cli.main(["config", "path"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(env_path)


def test_config_init_refuses_without_force_and_overwrites_with_force(tmp_path, capsys):
    cfg_path = _default_config_path(tmp_path)
    rc = cli.main(["config", "init"])
    assert rc == 0
    assert cfg_path.is_file()
    out = capsys.readouterr().out
    assert "config.toml" in out

    content = cfg_path.read_text(encoding="utf-8")
    assert "[defaults]" in content
    assert "[targets.work]" in content
    loaded = load_config_file(cfg_path, env={"HOME": str(tmp_path / "home")})
    assert loaded.defaults.mode == "hybrid"

    cfg_path.write_text("# user marker\n", encoding="utf-8")
    rc = cli.main(["config", "init"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "exists" in captured.err.lower()
    assert cfg_path.read_text(encoding="utf-8") == "# user marker\n"

    rc = cli.main(["config", "init", "--force"])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert "[defaults]" in cfg_path.read_text(encoding="utf-8")


def test_config_init_creates_parent_directories_for_explicit_path(tmp_path, capsys):
    nested = tmp_path / "nested" / "dir" / "my-config.toml"
    rc = cli.main(["config", "init", "--config", str(nested)])
    assert rc == 0
    assert nested.is_file()
    assert nested.parent.is_dir()
    assert "[defaults]" in nested.read_text(encoding="utf-8")

    rc = cli.main(["--config", str(nested), "config", "init"])
    assert rc == 1
    captured = capsys.readouterr()
    assert "exists" in captured.err.lower()


def test_config_show_json_human_and_overrides(tmp_path, capsys):
    cfg_path = tmp_path / "custom.toml"
    cfg_path.write_text(
        "[defaults]\n"
        'mode = "hybrid"\n'
        'compression_vsock = "lz4"\n'
        "\n"
        "[targets.work]\n"
        'target = "alice@work.lan"\n'
        'mode = "ssh"\n'
        'label = "Work VM"\n'
        'compression = "zstd"\n',
        encoding="utf-8",
    )

    rc = cli.main(["config", "show", "--config", str(cfg_path), "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["mode"] == "hybrid"
    assert data["vm_target"] == ""
    assert data["compression"] == "lz4"
    assert data["compression_explicit"] is False
    assert data["vsock_control_port"] == 5000
    assert data["mimetypes"] == "none"
    assert data["profile_name"] is None
    assert data["explicit_config_path"] == str(cfg_path.expanduser().resolve())

    rc = cli.main(["config", "show", "--config", str(cfg_path), "-t", "work", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["profile_name"] == "work"
    assert data["mode"] == "ssh"
    assert data["vm_target"] == "alice@work.lan"
    assert data["vm_label"] == "Work VM"
    assert data["compression"] == "zstd"
    assert data["compression_explicit"] is True
    assert data["no_gpu"] is True
    assert data["no_gpu_explicit"] is False
    assert data["target_id"] == "ssh:alice@work.lan"
    assert data["target_cache_key"]

    rc = cli.main(["config", "show", "--config", str(cfg_path)])
    assert rc == 0
    human = capsys.readouterr().out
    assert "mode" in human
    assert "hybrid" in human
    assert "compression" in human

    rc = cli.main(
        [
            "config",
            "show",
            "--config",
            str(cfg_path),
            "-t",
            "work",
            "-c",
            "none",
            "--no-gpu",
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["compression"] == "none"
    assert data["compression_explicit"] is True
    assert data["no_gpu"] is True
    assert data["no_gpu_explicit"] is True


def test_config_show_uses_env_precedence(monkeypatch, capsys):
    monkeypatch.setenv("WAYPORT_TARGET", "alice@env.lan")
    monkeypatch.setenv("WAYPORT_COMPRESSION", "zstd")
    rc = cli.main(["config", "show", "--json", "-c", "none"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["vm_target"] == "alice@env.lan"
    assert data["compression"] == "none"
    assert data["compression_explicit"] is True


def test_config_show_missing_explicit_config_errors(tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["config", "show", "--config", str(missing), "--json"])
    assert excinfo.value.code == 2


# ------------------------------------------------------------------------------
# Guest internal subcommand parsing
# ------------------------------------------------------------------------------


def test_parse_guest_daemon():
    parser = _parser()
    args = parser.parse_args(["guest", "daemon", "--control-port", "5055", "--oneshot"])
    assert args.command == "guest"
    assert args.guest_command == "daemon"
    assert args.control_port == 5055
    assert args.oneshot is True
    assert args.stdio is False

    args = parser.parse_args(["guest", "daemon", "--stdio"])
    assert args.control_port is None
    assert args.oneshot is False
    assert args.stdio is True

    with pytest.raises(SystemExit):
        parser.parse_args(["guest", "daemon", "--oneshot", "--stdio"])


def test_parse_guest_wrapper():
    parser = _parser()
    args = parser.parse_args(
        [
            "guest",
            "wrapper",
            "--vsock-port",
            "5100",
            "--expect-tray",
            "--",
            "firefox",
            "-c",
            "prof",
            "--mode=app",
        ]
    )
    assert args.command == "guest"
    assert args.guest_command == "wrapper"
    assert args.vsock_port == 5100
    assert args.unix_sock is None
    assert args.inner is False
    assert args.expect_tray is True
    assert args.cmd == ["firefox", "-c", "prof", "--mode=app"]

    args = parser.parse_args(
        [
            "guest",
            "wrapper",
            "--unix-sock",
            "/run/user/1000/wayport.sock",
            "--",
            "gedit",
            "--debug",
            "--help",
        ]
    )
    assert args.unix_sock == "/run/user/1000/wayport.sock"
    assert args.cmd == ["gedit", "--debug", "--help"]

    args = parser.parse_args(
        ["guest", "wrapper", "--inner", "firefox", "--version", "--mode=app"]
    )
    assert args.inner is True
    assert args.cmd == ["firefox", "--version", "--mode=app"]

    with pytest.raises(SystemExit):
        parser.parse_args(
            ["guest", "wrapper", "--vsock-port", "5100", "--unix-sock", "/tmp/x", "--", "firefox"]
        )


def test_parse_guest_tray_agent():
    parser = _parser()
    args = parser.parse_args(["guest", "tray-agent", "--vsock", "5001"])
    assert args.command == "guest"
    assert args.guest_command == "tray-agent"
    assert args.vsock == 5001
    assert args.stdio is False

    args = parser.parse_args(["guest", "tray-agent", "--stdio"])
    assert args.vsock is None
    assert args.stdio is True

    with pytest.raises(SystemExit):
        parser.parse_args(["guest", "tray-agent", "--vsock", "5001", "--stdio"])


# ------------------------------------------------------------------------------
# Subcommand dispatch to real handlers
# ------------------------------------------------------------------------------


def test_cli_dispatches_all_subcommands_to_handlers(monkeypatch):
    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
    codes = {
        "list": 11,
        "export": 12,
        "run": 13,
        "remove": 14,
        "tray-daemon": 15,
        "install-guest": 16,
        "doctor": 17,
        "guest daemon": 18,
        "guest wrapper": 19,
        "guest tray-agent": 20,
    }

    def make_recorder(name: str, code: int):
        def handler(*args: object, **kwargs: object) -> int:
            calls.append((name, args, kwargs))
            return code

        return handler

    targets = [
        ("list", host_exporter, "list_guest_applications"),
        ("export", host_exporter, "export_applications"),
        ("run", host_runner, "run_guest_application"),
        ("remove", host_exporter, "remove_applications"),
        ("tray-daemon", host_tray_daemon, "run_host_tray_daemon"),
        ("install-guest", host_exporter, "install_guest_components"),
        ("doctor", host_doctor, "run_doctor"),
        ("guest daemon", guest_daemon, "run_guest_daemon"),
        ("guest wrapper", guest_wrapper, "run_guest_wrapper"),
        ("guest tray-agent", guest_tray_agent, "run_guest_tray_agent"),
    ]
    for name, module, attr in targets:
        monkeypatch.setattr(module, attr, make_recorder(name, codes[name]))

    assert cli.main(["-t", "u@h", "list"]) == codes["list"]
    name, args, kwargs = calls[-1]
    assert name == "list"
    assert kwargs == {}
    (cfg,) = args
    assert isinstance(cfg, RuntimeConfig)
    assert cfg.mode == "hybrid"
    assert cfg.vm_target == "u@h"

    assert cli.main([
        "-t", "u@h", "export", "--mimetypes", "custom-schemes", "firefox", "gimp",
    ]) == codes["export"]
    name, args, kwargs = calls[-1]
    assert name == "export"
    cfg, apps = args
    assert isinstance(cfg, RuntimeConfig)
    assert cfg.mimetypes == "custom-schemes"
    assert apps == ["firefox", "gimp"]

    assert cli.main([
        "-t", "u@h", "run", "--no-tray", "--", "firefox", "--private-window",
    ]) == codes["run"]
    name, args, kwargs = calls[-1]
    assert name == "run"
    cfg, cmd = args
    assert isinstance(cfg, RuntimeConfig)
    assert cfg.auto_start_tray is False
    assert cmd == ["firefox", "--private-window"]

    assert cli.main(["-t", "u@h", "remove", "--all"]) == codes["remove"]
    name, args, kwargs = calls[-1]
    assert name == "remove"
    assert args[1] == []
    assert kwargs == {"remove_all": True}

    assert cli.main(["-t", "u@h", "remove", "firefox"]) == codes["remove"]
    name, args, kwargs = calls[-1]
    assert args[1] == ["firefox"]
    assert kwargs == {"remove_all": False}

    assert cli.main(["-t", "u@h", "tray-daemon"]) == codes["tray-daemon"]
    name, args, kwargs = calls[-1]
    assert name == "tray-daemon"
    assert isinstance(args[0], RuntimeConfig)

    assert cli.main(["install-guest", "--local"]) == codes["install-guest"]
    name, args, kwargs = calls[-1]
    assert name == "install-guest"
    assert kwargs == {"local": True}

    assert cli.main(["-t", "u@h", "install-guest"]) == codes["install-guest"]
    name, args, kwargs = calls[-1]
    assert kwargs == {"local": False}

    assert cli.main(["doctor", "--mode", "ssh"]) == codes["doctor"]
    name, args, kwargs = calls[-1]
    assert name == "doctor"
    assert isinstance(args[0], RuntimeConfig)
    assert args[0].mode == "ssh"

    assert cli.main([
        "guest", "daemon", "--oneshot", "--control-port", "5055", "--debug",
    ]) == codes["guest daemon"]
    name, args, kwargs = calls[-1]
    assert name == "guest daemon"
    assert args == ()
    assert kwargs == {
        "control_port": 5055,
        "oneshot": True,
        "stdio": False,
        "debug": True,
    }

    assert cli.main([
        "guest",
        "wrapper",
        "--vsock-port",
        "5100",
        "--compression",
        "lz4",
        "--gpu",
        "--expect-tray",
        "--no-portal-routing",
        "--no-singleton-takeover",
        "--no-vulkan-lvp",
        "--guest-locale",
        "de_DE.UTF-8",
        "--debug",
        "--",
        "firefox",
        "-c",
        "prof",
    ]) == codes["guest wrapper"]
    name, args, kwargs = calls[-1]
    assert name == "guest wrapper"
    assert args == ()
    assert kwargs == {
        "cmd": ["firefox", "-c", "prof"],
        "vsock_port": 5100,
        "unix_sock": None,
        "inner": False,
        "compression": "lz4",
        "no_gpu": False,
        "expect_tray": True,
        "enable_portal_routing": False,
        "enable_singleton_takeover": False,
        "vulkan_use_lvp": False,
        "guest_locale": "de_DE.UTF-8",
        "debug": True,
    }

    assert cli.main(["guest", "tray-agent", "--vsock", "5001", "--debug"]) == codes[
        "guest tray-agent"
    ]
    name, args, kwargs = calls[-1]
    assert name == "guest tray-agent"
    assert kwargs == {"vsock_port": 5001, "stdio": False, "debug": True}

    assert cli.main(["guest", "tray-agent", "--stdio"]) == codes["guest tray-agent"]
    name, args, kwargs = calls[-1]
    assert kwargs == {"vsock_port": None, "stdio": True, "debug": False}


def test_cli_reports_runtime_transport_and_config_errors(monkeypatch, capsys):
    def raise_transport(cfg):
        raise TransportError("transport boom")

    monkeypatch.setattr(host_exporter, "list_guest_applications", raise_transport)
    assert cli.main(["-t", "u@h", "list"]) == 1
    assert "[ERROR] transport boom" in capsys.readouterr().err

    def raise_config(cfg):
        raise ConfigError("config boom")

    monkeypatch.setattr(host_doctor, "run_doctor", raise_config)
    assert cli.main(["doctor"]) == 1
    assert "[ERROR] config boom" in capsys.readouterr().err


def test_guest_tray_agent_requires_transport(capsys):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["guest", "tray-agent"])
    assert excinfo.value.code == 2
    assert "--vsock" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["-t", "u@h", "run"],
        ["-t", "u@h", "remove"],
        ["--mode", "vsock", "--cid", "2", "list"],
        ["-t", "u@h", "--tray-port", "5000", "list"],
        ["guest", "wrapper", "--", "firefox"],
        ["guest", "wrapper", "--inner"],
        ["guest", "tray-agent", "--vsock", "0"],
    ],
)
def test_commands_validate_before_dispatch(argv):
    with pytest.raises(SystemExit):
        cli.main(argv)


# ------------------------------------------------------------------------------
# Round 2 review regressions (R1-1, R1-2, R1-3, R1-4)
# ------------------------------------------------------------------------------


def _roundtrip_cli_config(cfg: RuntimeConfig) -> RuntimeConfig:
    parser = _parser()
    parsed = parser.parse_args([*cfg.cli_target_args(), "run", "--", "true"])
    return cli._build_config_from_args(parsed, require_target=False)


def _assert_config_roundtrip(orig: RuntimeConfig) -> RuntimeConfig:
    rebuilt = _roundtrip_cli_config(orig)
    for field_name in (
        "mode",
        "vm_target",
        "vsock_cid",
        "vm_label",
        "vm_slug",
        "target_id",
        "target_cache_key",
        "profile_name",
        "explicit_config_path",
    ):
        assert getattr(rebuilt, field_name) == getattr(orig, field_name), field_name
    assert rebuilt.systemd_service_name == orig.systemd_service_name
    return rebuilt


def test_cli_target_args_roundtrip_profile_identity_and_cid(tmp_path):
    cfg_path = tmp_path / "work.toml"
    cfg_path.write_text(
        "[defaults]\n"
        'compression_vsock = "lz4"\n'
        "\n"
        "[targets.work]\n"
        'target = "alice@192.168.122.50"\n'
        'mode = "hybrid"\n'
        "cid = 6\n"
        'label = "Work VM"\n'
        "enable_portal_routing = false\n"
        "enable_singleton_takeover = false\n"
        "vulkan_use_lvp = false\n"
        "auto_start_tray = false\n"
        'compression = "zstd"\n'
        "no_gpu = false\n"
        'mimetypes = "schemes"\n',
        encoding="utf-8",
    )
    orig = build_runtime_config(vm_target="work", config_path=cfg_path)
    assert orig.profile_name == "work"
    assert orig.vsock_cid == 6
    assert orig.vm_label == "Work VM"
    assert orig.enable_portal_routing is False

    rebuilt = _assert_config_roundtrip(orig)
    for field_name in (
        "enable_portal_routing",
        "enable_singleton_takeover",
        "vulkan_use_lvp",
        "auto_start_tray",
        "mimetypes",
        "compression",
        "compression_explicit",
        "no_gpu",
        "no_gpu_explicit",
    ):
        assert getattr(rebuilt, field_name) == getattr(orig, field_name), field_name
    assert rebuilt.vsock_cid == 6
    assert rebuilt.vm_label == "Work VM"


def test_cli_target_args_roundtrip_hybrid_with_cid():
    orig = build_runtime_config(mode="hybrid", vm_target="alice@vm", vsock_cid=6)
    rebuilt = _assert_config_roundtrip(orig)
    assert rebuilt.vsock_cid == 6
    assert rebuilt.vm_label == "vm"


def test_cli_target_args_roundtrip_vsock_variants(tmp_path):
    orig_label = build_runtime_config(mode="vsock", vsock_cid=3, vm_target="dev-vm")
    _assert_config_roundtrip(orig_label)

    orig_cid_only = build_runtime_config(mode="vsock", vsock_cid=4)
    _assert_config_roundtrip(orig_cid_only)

    cfg_path = tmp_path / "vsock-profile.toml"
    cfg_path.write_text(
        '[targets.lab]\nmode = "vsock"\ncid = 5\nlabel = "Lab VM"\n', encoding="utf-8"
    )
    orig_profile = build_runtime_config(vm_target="lab", config_path=cfg_path)
    rebuilt_profile = _assert_config_roundtrip(orig_profile)
    assert rebuilt_profile.vsock_cid == 5
    assert rebuilt_profile.vm_label == "Lab VM"


def test_cli_target_args_roundtrip_ssh():
    orig = build_runtime_config(mode="ssh", vm_target="user@host.lan")
    _assert_config_roundtrip(orig)


def test_print_config_converts_path_values_for_json(capsys):
    cfg = RuntimeConfig(
        mode="hybrid",
        vm_target="u@h",
        vsock_cid=None,
        vm_label="h",
        vm_slug="h",
        compression="none",
        no_gpu=True,
        mask_idle_inhibit=True,
        vsock_control_port=5000,
        vsock_tray_port=5001,
        guest_bin_dir=Path("/tmp/guest-bin"),
    )
    cli._print_config(cfg, as_json=True)
    data = json.loads(capsys.readouterr().out)
    assert data["guest_bin_dir"] == "/tmp/guest-bin"


def test_no_tray_flag_sets_auto_start_tray_false(monkeypatch, capsys):
    rc = cli.main(["config", "show", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is True

    rc = cli.main(["config", "show", "--no-tray", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is False

    monkeypatch.setenv("WAYPORT_AUTO_START_TRAY", "0")
    rc = cli.main(["config", "show", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is False

    monkeypatch.setenv("WAYPORT_AUTO_START_TRAY", "1")
    rc = cli.main(["config", "show", "--no-tray", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is False

    rc = cli.main(["config", "show", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is True


def test_no_tray_absent_respects_profile_auto_start_tray(tmp_path, capsys):
    cfg_path = tmp_path / "profile.toml"
    cfg_path.write_text(
        '[targets.work]\ntarget = "u@h"\nauto_start_tray = false\n', encoding="utf-8"
    )
    rc = cli.main(["config", "show", "--config", str(cfg_path), "-t", "work", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is False

    cfg_path.write_text(
        '[targets.work]\ntarget = "u@h"\nauto_start_tray = true\n', encoding="utf-8"
    )
    rc = cli.main(
        ["config", "show", "--config", str(cfg_path), "-t", "work", "--no-tray", "--json"]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["auto_start_tray"] is False


def test_parse_guest_wrapper_behavior_options_defaults():
    parser = _parser()
    args = parser.parse_args(
        ["guest", "wrapper", "--vsock-port", "5100", "--", "firefox", "-c", "prof"]
    )
    assert args.compression == "none"
    assert args.no_gpu is True
    assert args.enable_portal_routing is True
    assert args.enable_singleton_takeover is True
    assert args.vulkan_use_lvp is True
    assert args.guest_locale == "C.UTF-8"
    assert not args.debug
    assert args.config is None
    assert args.cmd == ["firefox", "-c", "prof"]


def test_parse_guest_wrapper_behavior_options_overrides_and_stopping():
    parser = _parser()
    args = parser.parse_args(
        [
            "guest",
            "wrapper",
            "--vsock-port",
            "5100",
            "--compression",
            "lz4",
            "--no-gpu",
            "--",
            "firefox",
            "-c",
            "prof",
            "--debug",
            "--help",
        ]
    )
    assert args.compression == "lz4"
    assert args.no_gpu is True
    assert not args.debug
    assert args.cmd == ["firefox", "-c", "prof", "--debug", "--help"]

    args = parser.parse_args(
        [
            "guest",
            "wrapper",
            "--unix-sock",
            "/run/user/1000/wp.sock",
            "-c",
            "zstd",
            "--gpu",
            "--no-portal-routing",
            "--no-singleton-takeover",
            "--no-vulkan-lvp",
            "--guest-locale",
            "de_DE.UTF-8",
            "--expect-tray",
            "--debug",
            "--config",
            "/tmp/w.toml",
            "--",
            "gedit",
            "--gpu",
            "--no-portal-routing",
        ]
    )
    assert args.unix_sock == "/run/user/1000/wp.sock"
    assert args.compression == "zstd"
    assert args.no_gpu is False
    assert args.enable_portal_routing is False
    assert args.enable_singleton_takeover is False
    assert args.vulkan_use_lvp is False
    assert args.guest_locale == "de_DE.UTF-8"
    assert args.expect_tray is True
    assert args.debug is True
    assert args.config == "/tmp/w.toml"
    assert args.cmd == ["gedit", "--gpu", "--no-portal-routing"]

    with pytest.raises(SystemExit):
        parser.parse_args(
            ["guest", "wrapper", "--vsock-port", "5100", "--compression", "bogus", "--", "x"]
        )
    with pytest.raises(SystemExit):
        parser.parse_args(
            ["guest", "wrapper", "--vsock-port", "5100", "--gpu", "--no-gpu", "--", "x"]
        )


def test_parse_guest_debug_and_config_positions():
    parser = _parser()
    args = parser.parse_args(["guest", "daemon", "--oneshot", "--debug"])
    assert args.debug is True
    assert args.oneshot is True

    args = parser.parse_args(["guest", "--debug", "daemon", "--stdio"])
    assert args.debug is True
    assert args.stdio is True

    args = parser.parse_args(["--debug", "guest", "daemon", "--oneshot"])
    assert args.debug is True

    args = parser.parse_args(["guest", "daemon", "--oneshot", "--config", "/tmp/d.toml"])
    assert args.config == "/tmp/d.toml"

    args = parser.parse_args(["guest", "--config", "/tmp/g.toml", "daemon", "--oneshot"])
    assert args.config == "/tmp/g.toml"

    args = parser.parse_args(["guest", "tray-agent", "--vsock", "5001", "--debug"])
    assert args.debug is True
    assert args.vsock == 5001

    args = parser.parse_args(["guest", "--debug", "tray-agent", "--vsock", "5001"])
    assert args.debug is True

    args = parser.parse_args(
        ["guest", "tray-agent", "--vsock", "5001", "--config", "/tmp/t.toml"]
    )
    assert args.config == "/tmp/t.toml"


def test_config_command_accepts_config_flag_in_all_positions(tmp_path, capsys):
    parser = _parser()
    assert parser.parse_args(["--config", "/tmp/a.toml", "config", "path"]).config == "/tmp/a.toml"
    assert parser.parse_args(["config", "--config", "/tmp/a.toml", "path"]).config == "/tmp/a.toml"
    assert parser.parse_args(["config", "path", "--config", "/tmp/a.toml"]).config == "/tmp/a.toml"

    args = parser.parse_args(
        ["--config", "/tmp/a.toml", "config", "--config", "/tmp/b.toml", "path"]
    )
    assert args.config == "/tmp/b.toml"

    args = parser.parse_args(
        [
            "--config",
            "/tmp/a.toml",
            "config",
            "--config",
            "/tmp/b.toml",
            "path",
            "--config",
            "/tmp/c.toml",
        ]
    )
    assert args.config == "/tmp/c.toml"

    cfg = tmp_path / "mid.toml"
    cfg.write_text('[defaults]\nmode = "ssh"\n', encoding="utf-8")
    rc = cli.main(["config", "--config", str(cfg), "show", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "ssh"

    rc = cli.main(["config", "--config", str(cfg), "path"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == str(cfg)


def test_negative_numeric_target_in_vsock_mode_errors(monkeypatch):
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["-m", "vsock", "-t", "-1", "list"])
    assert excinfo.value.code == 2

    monkeypatch.setenv("WAYPORT_MODE", "vsock")
    monkeypatch.setenv("WAYPORT_TARGET", "-1")
    with pytest.raises(SystemExit) as excinfo_env:
        cli.main(["list"])
    assert excinfo_env.value.code == 2
