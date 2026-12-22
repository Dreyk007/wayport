# SPDX-License-Identifier: GPL-3.0-or-later
"""Symmetric CLI parser and Stage 1 command dispatch for wayport."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from dataclasses import fields
from pathlib import Path
from typing import Any

from wayport import __version__, get_build_id
from wayport.config import (
    RuntimeConfig,
    build_runtime_config,
    render_default_config_toml,
    resolve_config_path,
)
from wayport.constants import (
    DEFAULT_TRANSPORT_MODE,
    VALID_COMPRESSIONS,
    VALID_MIMETYPES_POLICIES,
    VSOCK_CONTROL_PORT,
    VSOCK_TRAY_PORT,
    WAYPIPE_COMPRESSION_SSH,
    WAYPIPE_COMPRESSION_VSOCK,
    ConfigError,
    TransportError,
)


class _WayportArgumentParser(argparse.ArgumentParser):
    """Argument parser that strips a leading `--` separator from remainder cmds once."""

    _strip_leading_separator: bool = False

    def parse_args(
        self,
        args: Iterable[str] | None = None,
        namespace: Any = None,
    ) -> Any:
        parsed = super().parse_args(args, namespace)
        if self._strip_leading_separator:
            cmd = getattr(parsed, "cmd", None)
            if isinstance(cmd, list) and cmd and cmd[0] == "--":
                parsed.cmd = cmd[1:]
        return parsed


def _add_common_transport_args(
    target_parser: argparse.ArgumentParser,
    *,
    suppress_defaults: bool = False,
) -> None:
    default_val: str | None = argparse.SUPPRESS if suppress_defaults else None
    target_parser.add_argument(
        "-m",
        "--mode",
        choices=("hybrid", "vsock", "socket", "ssh"),
        default=default_val,
        help=(
            "Transport mode: hybrid (SSH control + VSOCK data), vsock/socket (pure VSOCK), "
            f"ssh (pure SSH). Default: {DEFAULT_TRANSPORT_MODE}"
        ),
    )
    target_parser.add_argument(
        "-t",
        "--target",
        dest="target",
        default=default_val,
        help=(
            "Remote SSH target (user@host) for hybrid/ssh modes, or optional label / "
            "vsock://<CID> / profile name in vsock mode"
        ),
    )
    target_parser.add_argument(
        "--cid",
        type=int,
        default=default_val,
        help="Guest AF_VSOCK CID (>= 3)",
    )
    target_parser.add_argument(
        "-c",
        "--compression",
        choices=VALID_COMPRESSIONS,
        default=default_val,
        help=(
            f"Waypipe compression (default: {WAYPIPE_COMPRESSION_VSOCK} for hybrid/vsock, "
            f"{WAYPIPE_COMPRESSION_SSH} for ssh)"
        ),
    )
    gpu_group = target_parser.add_mutually_exclusive_group()
    gpu_group.add_argument(
        "--no-gpu",
        dest="no_gpu",
        action="store_true",
        default=default_val,
        help="Pass --no-gpu to waypipe",
    )
    gpu_group.add_argument(
        "--gpu",
        dest="no_gpu",
        action="store_false",
        default=default_val,
        help="Allow GPU/DMABUF transfers in waypipe",
    )
    target_parser.add_argument(
        "--control-port",
        type=int,
        default=default_val,
        help=f"Guest AF_VSOCK control RPC port (default: {VSOCK_CONTROL_PORT})",
    )
    target_parser.add_argument(
        "--tray-port",
        type=int,
        default=default_val,
        help=f"Host AF_VSOCK tray bridge port (default: {VSOCK_TRAY_PORT})",
    )
    target_parser.add_argument(
        "--no-tray",
        action="store_true",
        default=argparse.SUPPRESS if suppress_defaults else False,
        help="Do not auto-start or modify the host systemd tray service during `run`",
    )
    target_parser.add_argument(
        "--debug",
        action="store_true",
        default=default_val,
        help="Enable verbose bridge/session diagnostic logging (or set WAYPORT_DEBUG=1)",
    )
    target_parser.add_argument(
        "--config",
        default=default_val,
        metavar="PATH",
        help="Path to config.toml (overrides WAYPORT_CONFIG and the XDG default)",
    )


def _add_guest_debug_config_args(target_parser: argparse.ArgumentParser) -> None:
    target_parser.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Enable verbose diagnostic logging",
    )
    target_parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Path to config.toml (overrides WAYPORT_CONFIG and the XDG default)",
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = _WayportArgumentParser(
        prog="wayport",
        description=(
            "Seamless KVM & remote Linux application exporter, runner, System Tray "
            "& Desktop Notification bridge for KDE Plasma 6 (Wayland)."
        ),
    )
    parser._strip_leading_separator = True
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"%(prog)s {__version__} (build {get_build_id()})",
    )
    _add_common_transport_args(parser, suppress_defaults=False)

    common_sub = _WayportArgumentParser(add_help=False)
    _add_common_transport_args(common_sub, suppress_defaults=True)

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "list",
        parents=[common_sub],
        help="List available GUI applications inside the guest",
    )

    export_parser = subparsers.add_parser(
        "export",
        parents=[common_sub],
        help="Export applications and enable the host tray bridge",
    )
    export_parser.add_argument(
        "--mimetypes",
        choices=VALID_MIMETYPES_POLICIES,
        default=None,
        help="MIME association policy written to exported .desktop launchers",
    )
    export_parser.add_argument(
        "apps",
        nargs="+",
        help="Application IDs to export (e.g. google-chrome org.kde.dolphin)",
    )

    run_parser = subparsers.add_parser(
        "run",
        parents=[common_sub],
        help="Run a guest command directly via waypipe (POSIX option stopping after <cmd>)",
    )
    run_parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="Guest command and arguments (wayport flags stop at `--` or the first command token)",
    )

    remove_parser = subparsers.add_parser(
        "remove",
        parents=[common_sub],
        help="Remove exported applications from the host",
    )
    remove_parser.add_argument("apps", nargs="*", help="Application IDs to remove")
    remove_parser.add_argument(
        "--all",
        action="store_true",
        help="Remove all exported apps, icons, and tray service for this VM",
    )

    subparsers.add_parser(
        "tray-daemon",
        parents=[common_sub],
        help="Run the host-side System Tray & Notification bridge daemon",
    )

    install_guest_parser = subparsers.add_parser(
        "install-guest",
        parents=[common_sub],
        help="Install guest helper scripts and pure-VSOCK `wayport-guest.service`",
    )
    install_guest_parser.add_argument(
        "--local",
        action="store_true",
        help="Install locally inside the guest VM (no SSH required)",
    )

    subparsers.add_parser(
        "doctor",
        parents=[common_sub],
        help="Check host & guest readiness for the selected transport mode",
    )

    config_parser = subparsers.add_parser(
        "config",
        parents=[common_sub],
        help="Inspect or initialize wayport configuration",
    )
    config_subparsers = config_parser.add_subparsers(dest="config_command", required=True)
    config_subparsers.add_parser(
        "path",
        parents=[common_sub],
        help="Print the resolved config.toml path",
    )
    config_init_parser = config_subparsers.add_parser(
        "init",
        parents=[common_sub],
        help="Write a documented default config.toml",
    )
    config_init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config.toml",
    )
    config_show_parser = config_subparsers.add_parser(
        "show",
        parents=[common_sub],
        help="Show the resolved runtime configuration",
    )
    config_show_parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit the resolved configuration as a JSON object",
    )

    guest_parser = subparsers.add_parser(
        "guest",
        help="Internal guest-side helper commands",
    )
    _add_guest_debug_config_args(guest_parser)
    guest_subparsers = guest_parser.add_subparsers(dest="guest_command", required=True)

    daemon_parser = guest_subparsers.add_parser(
        "daemon",
        help="Run the guest control daemon",
    )
    daemon_parser.add_argument(
        "--control-port",
        type=int,
        default=argparse.SUPPRESS,
        help=f"AF_VSOCK control port (default: {VSOCK_CONTROL_PORT})",
    )
    daemon_mode = daemon_parser.add_mutually_exclusive_group()
    daemon_mode.add_argument(
        "--oneshot",
        action="store_true",
        help="Serve a single request over stdin/stdout and exit",
    )
    daemon_mode.add_argument(
        "--stdio",
        action="store_true",
        help="Serve JSON-RPC over stdin/stdout",
    )
    _add_guest_debug_config_args(daemon_parser)

    wrapper_parser = guest_subparsers.add_parser(
        "wrapper",
        help="Launch a guest command wrapper",
    )
    wrapper_mode = wrapper_parser.add_mutually_exclusive_group()
    wrapper_mode.add_argument(
        "--vsock-port",
        type=int,
        default=None,
        help="Host AF_VSOCK port used by waypipe server",
    )
    wrapper_mode.add_argument(
        "--unix-sock",
        default=None,
        help="Host-forwarded AF_UNIX socket path used by waypipe server",
    )
    wrapper_mode.add_argument(
        "--inner",
        action="store_true",
        help="Inner mode invoked by `waypipe server`",
    )
    wrapper_parser.add_argument(
        "--expect-tray",
        action="store_true",
        help="Expect the tray agent to attach during this session",
    )
    wrapper_parser.add_argument(
        "-c",
        "--compression",
        choices=VALID_COMPRESSIONS,
        default="none",
        help="Waypipe compression mode",
    )
    wrapper_gpu = wrapper_parser.add_mutually_exclusive_group()
    wrapper_gpu.add_argument(
        "--no-gpu",
        dest="no_gpu",
        action="store_true",
        default=True,
        help="Pass --no-gpu to waypipe",
    )
    wrapper_gpu.add_argument(
        "--gpu",
        dest="no_gpu",
        action="store_false",
        help="Allow GPU/DMABUF transfers in waypipe",
    )
    wrapper_portal = wrapper_parser.add_mutually_exclusive_group()
    wrapper_portal.add_argument(
        "--portal-routing",
        dest="enable_portal_routing",
        action="store_true",
        default=True,
        help="Route xdg-desktop-portal requests to the host",
    )
    wrapper_portal.add_argument(
        "--no-portal-routing",
        dest="enable_portal_routing",
        action="store_false",
        help="Disable xdg-desktop-portal routing",
    )
    wrapper_singleton = wrapper_parser.add_mutually_exclusive_group()
    wrapper_singleton.add_argument(
        "--singleton-takeover",
        dest="enable_singleton_takeover",
        action="store_true",
        default=True,
        help="Take over conflicting local-only guest app instances",
    )
    wrapper_singleton.add_argument(
        "--no-singleton-takeover",
        dest="enable_singleton_takeover",
        action="store_false",
        help="Disable singleton takeover",
    )
    wrapper_vulkan = wrapper_parser.add_mutually_exclusive_group()
    wrapper_vulkan.add_argument(
        "--vulkan-lvp",
        dest="vulkan_use_lvp",
        action="store_true",
        default=True,
        help="Force Vulkan Lavapipe (lvp) inside the guest",
    )
    wrapper_vulkan.add_argument(
        "--no-vulkan-lvp",
        dest="vulkan_use_lvp",
        action="store_false",
        help="Disable forcing Vulkan Lavapipe",
    )
    wrapper_parser.add_argument(
        "--guest-locale",
        default="C.UTF-8",
        help="Locale exported inside the guest wrapper (default: C.UTF-8)",
    )
    _add_guest_debug_config_args(wrapper_parser)
    wrapper_parser.add_argument(
        "cmd",
        nargs=argparse.REMAINDER,
        help="Guest command and arguments (wayport flags stop at `--` or the first command token)",
    )

    tray_agent_parser = guest_subparsers.add_parser(
        "tray-agent",
        help="Run the guest StatusNotifierItem & notification agent",
    )
    tray_transport = tray_agent_parser.add_mutually_exclusive_group()
    tray_transport.add_argument(
        "--vsock",
        type=int,
        default=None,
        metavar="PORT",
        help="Connect to the host tray daemon over AF_VSOCK",
    )
    tray_transport.add_argument(
        "--stdio",
        action="store_true",
        help="Bridge tray traffic over stdin/stdout (SSH mode)",
    )
    _add_guest_debug_config_args(tray_agent_parser)

    return parser


def _build_config_from_args(
    args: argparse.Namespace,
    *,
    require_target: bool,
    config_path: Path | None = None,
) -> RuntimeConfig:
    if config_path is None:
        raw_config = getattr(args, "config", None)
        if raw_config:
            config_path = Path(raw_config)
    return build_runtime_config(
        mode=getattr(args, "mode", None),
        vm_target=getattr(args, "target", None),
        vsock_cid=getattr(args, "cid", None),
        compression=getattr(args, "compression", None),
        no_gpu=getattr(args, "no_gpu", None),
        tray_port=getattr(args, "tray_port", None),
        control_port=getattr(args, "control_port", None),
        debug=getattr(args, "debug", None),
        mimetypes=getattr(args, "mimetypes", None),
        auto_start_tray=False if getattr(args, "no_tray", False) else None,
        require_target=require_target,
        config_path=config_path,
    )


def _build_config_or_exit(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    require_target: bool,
    config_path: Path | None,
) -> RuntimeConfig:
    try:
        return _build_config_from_args(args, require_target=require_target, config_path=config_path)
    except ConfigError as exc:
        parser.error(str(exc))


def _json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return value


def _print_config(cfg: RuntimeConfig, *, as_json: bool) -> None:
    payload = {field.name: getattr(cfg, field.name) for field in fields(cfg)}
    if as_json:
        print(json.dumps(_json_safe(payload), indent=2, sort_keys=True))
        return
    width = max(len(name) for name in payload)
    for name, value in payload.items():
        print(f"{name:<{width}}  {value}")


def _handle_config_command(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    config_path: Path | None,
) -> int:
    sub = args.config_command
    if sub == "path":
        print(resolve_config_path(config_path))
        return 0
    if sub == "init":
        target_path = resolve_config_path(config_path)
        if target_path.exists() and not args.force:
            print(
                f"[ERROR] Config file already exists: {target_path} (use --force to overwrite)",
                file=sys.stderr,
            )
            return 1
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(render_default_config_toml(), encoding="utf-8")
        print(f"[OK] Wrote {target_path}")
        return 0
    if sub == "show":
        cfg = _build_config_or_exit(
            parser, args, require_target=False, config_path=config_path
        )
        _print_config(cfg, as_json=bool(getattr(args, "json_output", False)))
        return 0
    parser.error(f"Unknown config subcommand: {sub}")


def _handle_guest_command(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    config_path: Path | None,
) -> int:
    sub = args.guest_command
    if sub == "daemon":
        cfg = _build_config_or_exit(
            parser, args, require_target=False, config_path=config_path
        )
        from wayport.guest.daemon import run_guest_daemon

        return run_guest_daemon(
            control_port=cfg.vsock_control_port,
            oneshot=bool(args.oneshot),
            stdio=bool(args.stdio),
            debug=cfg.debug,
        )
    if sub == "wrapper":
        if args.vsock_port is None and args.unix_sock is None and not args.inner:
            parser.error("`guest wrapper` requires one of --vsock-port, --unix-sock, or --inner.")
        if args.vsock_port is not None and not (1 <= args.vsock_port <= 65535):
            parser.error(f"--vsock-port must be in range 1..65535, got {args.vsock_port}.")
        if not args.cmd:
            parser.error("`guest wrapper` requires a guest command.")
        cfg = _build_config_or_exit(
            parser, args, require_target=False, config_path=config_path
        )
        from wayport.guest.wrapper import run_guest_wrapper

        return run_guest_wrapper(
            cmd=args.cmd,
            vsock_port=args.vsock_port,
            unix_sock=args.unix_sock,
            inner=bool(args.inner),
            compression=args.compression,
            no_gpu=bool(args.no_gpu),
            expect_tray=bool(args.expect_tray),
            enable_portal_routing=bool(args.enable_portal_routing),
            enable_singleton_takeover=bool(args.enable_singleton_takeover),
            vulkan_use_lvp=bool(args.vulkan_use_lvp),
            guest_locale=str(args.guest_locale),
            debug=cfg.debug,
        )
    if sub == "tray-agent":
        vsock_port = getattr(args, "vsock", None)
        if vsock_port is not None and not (1 <= vsock_port <= 65535):
            parser.error(f"--vsock must be in range 1..65535, got {vsock_port}.")
        if vsock_port is None and not bool(args.stdio):
            parser.error("`guest tray-agent` requires one of --vsock or --stdio.")
        cfg = _build_config_or_exit(
            parser, args, require_target=False, config_path=config_path
        )
        from wayport.guest.tray_agent import run_guest_tray_agent

        return run_guest_tray_agent(
            vsock_port=vsock_port,
            stdio=bool(args.stdio),
            debug=cfg.debug,
        )
    parser.error(f"Unknown guest subcommand: {sub}")


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    command: str = args.command
    raw_config = getattr(args, "config", None)
    config_path = Path(raw_config) if raw_config else None

    try:
        if command == "config":
            return _handle_config_command(parser, args, config_path)
        if command == "guest":
            return _handle_guest_command(parser, args, config_path)
        if command == "list":
            cfg = _build_config_or_exit(
                parser, args, require_target=True, config_path=config_path
            )
            from wayport.host.exporter import list_guest_applications

            return list_guest_applications(cfg)
        if command == "export":
            cfg = _build_config_or_exit(
                parser, args, require_target=True, config_path=config_path
            )
            from wayport.host.exporter import export_applications

            return export_applications(cfg, args.apps)
        if command == "run":
            if not args.cmd:
                parser.error("`run` requires a guest command.")
            cfg = _build_config_or_exit(
                parser, args, require_target=True, config_path=config_path
            )
            from wayport.host.runner import run_guest_application

            return run_guest_application(cfg, args.cmd)
        if command == "remove":
            if not args.all and not args.apps:
                parser.error("Specify at least one app ID or use --all.")
            cfg = _build_config_or_exit(
                parser, args, require_target=True, config_path=config_path
            )
            from wayport.host.exporter import remove_applications

            return remove_applications(cfg, args.apps, remove_all=bool(args.all))
        if command == "tray-daemon":
            cfg = _build_config_or_exit(
                parser, args, require_target=True, config_path=config_path
            )
            from wayport.host.tray_daemon import run_host_tray_daemon

            return run_host_tray_daemon(cfg)
        if command == "install-guest":
            cfg = _build_config_or_exit(
                parser,
                args,
                require_target=not bool(args.local),
                config_path=config_path,
            )
            from wayport.host.exporter import install_guest_components

            return install_guest_components(cfg, local=bool(args.local))
        if command == "doctor":
            cfg = _build_config_or_exit(
                parser, args, require_target=False, config_path=config_path
            )
            from wayport.host.doctor import run_doctor

            return run_doctor(cfg)
    except BrokenPipeError:
        return 0
    except (TransportError, ConfigError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    parser.error(f"Unknown command: {command}")
