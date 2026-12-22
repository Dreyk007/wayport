# SPDX-License-Identifier: GPL-3.0-or-later
"""Python guest session wrapper replacing the legacy Bash `wayport-wrapper`."""

from __future__ import annotations

import asyncio
import contextlib
import os
import platform
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any, cast

from wayport import resolve_compiled_binary_path
from wayport.constants import (
    AUTO_DETECT_ELECTRON,
    CHROMIUM_BINARIES,
    CHROMIUM_EXTRA_FLAGS,
    ELECTRON_SHM_NUDGE_APPS,
    ELECTRON_SHM_NUDGE_DELAY_SEC,
    FAST_FORK_THRESHOLD_SEC,
    VMADDR_CID_HOST,
    CompressionMode,
)
from wayport.guest.portals import PortalSessionLease, setup_portal_routing
from wayport.guest.proc import (
    find_wayland_display_holders,
    get_ancestor_pids,
    has_other_live_wayport_instance,
    is_chromium_binary,
    set_child_subreaper,
    takeover_conflicting_singletons,
)
from wayport.stream_bridge import SocketStreamBridge

C_UTF8 = "C.UTF-8"
NOTIFICATIONS_BUS_NAME = "org.freedesktop.Notifications"
NOTIFICATION_WAIT_TIMEOUT_SEC = 2.0
NOTIFICATION_POLL_INTERVAL_SEC = 0.1
DBUS_ACTIVATION_POLL_INTERVAL_SEC = 1.0

SESSION_ENV_DEFAULTS: dict[str, str] = {
    "NO_AT_BRIDGE": "1",
    "XDG_CURRENT_DESKTOP": "KDE",
    "KDE_SESSION_VERSION": "6",
    "GTK_USE_PORTAL": "1",
    "QT_QPA_PLATFORM": "wayland",
    "QT_QPA_PLATFORMTHEME": "kde",
    "GDK_BACKEND": "wayland,x11",
    "ELECTRON_OZONE_PLATFORM_HINT": "wayland",
    "MOZ_ENABLE_WAYLAND": "1",
    "SDL_VIDEODRIVER": "wayland",
}

SINGLETON_SKIP_BINS: frozenset[str] = frozenset({
    "sh",
    "bash",
    "dash",
    "zsh",
    "fish",
    "env",
    "python",
    "python3",
    "node",
    "perl",
    "ruby",
    "java",
    "flatpak",
    "snap",
})


def _normalize_returncode(rc: int) -> int:
    return 128 + abs(rc) if rc < 0 else rc


def _ensure_guest_env_defaults(env: MutableMapping[str, str]) -> Path:
    runtime_raw = env.get("XDG_RUNTIME_DIR", "")
    if not runtime_raw:
        runtime_raw = f"/run/user/{os.getuid()}"
        env["XDG_RUNTIME_DIR"] = runtime_raw
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_raw}/bus"
    return Path(runtime_raw)


def _resolve_config_home(env: MutableMapping[str, str]) -> Path:
    raw = env.get("XDG_CONFIG_HOME", "")
    if raw:
        candidate = Path(raw)
        if candidate.is_absolute():
            return candidate
    return Path(env.get("HOME", str(Path.home()))) / ".config"


def _resolve_self_wayport_cmd() -> list[str]:
    if (compiled_bin := resolve_compiled_binary_path()) is not None:
        return [str(compiled_bin)]
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0:
        candidate = Path(argv0)
        try:
            if candidate.name == "wayport" and candidate.exists() and os.access(candidate, os.X_OK):
                return [str(candidate.resolve())]
        except OSError:
            pass
    return [sys.executable, "-m", "wayport"]


def _waypipe_supports_vsock(waypipe_bin: str = "waypipe") -> bool:
    try:
        result = subprocess.run(
            [waypipe_bin, "--help"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    raw = result.stdout or b""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return "--vsock" in text


def _apply_locale(env: MutableMapping[str, str], guest_locale: str) -> None:
    """Applies `guest_locale` without ever setting `LC_ALL` (`BUG-8`)."""
    lc_all = env.get("LC_ALL")
    if lc_all is not None and lc_all.strip() == "":
        env.pop("LC_ALL", None)
    if guest_locale != C_UTF8:
        env["LANG"] = guest_locale
        return
    current_lang = env.get("LANG", "").strip()
    if current_lang in ("", "C", "POSIX"):
        env["LANG"] = C_UTF8


def _apply_session_env(child_env: MutableMapping[str, str]) -> None:
    """Adds headless Wayland/KDE6/portal defaults to the spawned app's environment."""
    child_env["WAYPORT_SESSION"] = "1"
    child_env["WAYPORT_INSTANCE_ID"] = f"wp-{os.getpid()}-{time.time_ns()}"
    child_env["XDG_SESSION_TYPE"] = "wayland"
    for key, value in SESSION_ENV_DEFAULTS.items():
        if not child_env.get(key, "").strip():
            child_env[key] = value


def _has_hardware_dri_render_node(
    dri_root: Path = Path("/dev/dri"),
    sys_drm_root: Path = Path("/sys/class/drm"),
) -> bool:
    try:
        nodes = sorted(dri_root.glob("renderD*"))
    except OSError:
        return False
    software_drivers = {
        "vkms",
        "vgem",
        "virtio_gpu",
        "qxl",
        "bochs",
        "cirrus",
        "vmwgfx",
        "simpledrm",
    }
    for node in nodes:
        driver_link = sys_drm_root / node.name / "device" / "driver"
        try:
            driver_name = Path(os.readlink(driver_link)).name.lower()
        except OSError:
            driver_name = ""
        if driver_name in software_drivers:
            continue
        return True
    return False


def _find_lvp_icd(icd_dir: Path = Path("/usr/share/vulkan/icd.d")) -> Path | None:
    try:
        candidates = sorted(icd_dir.glob("lvp_icd*.json"))
    except OSError:
        return None
    if not candidates:
        return None
    preferred = icd_dir / f"lvp_icd.{platform.machine()}.json"
    if preferred in candidates or preferred.exists():
        return preferred
    return candidates[0]


def _configure_vulkan_lvp(env: MutableMapping[str, str]) -> None:
    if env.get("VK_ICD_FILENAMES") or env.get("VK_DRIVER_FILES"):
        return
    if _has_hardware_dri_render_node():
        return
    icd = _find_lvp_icd()
    if icd is None:
        return
    env["VK_DRIVER_FILES"] = str(icd)
    env["VK_ICD_FILENAMES"] = str(icd)


async def _async_wait_for_notification_service(timeout: float) -> bool:
    from dbus_fast import BusType
    from dbus_fast.aio import MessageBus

    bus = await asyncio.wait_for(
        MessageBus(bus_type=BusType.SESSION).connect(),
        timeout=timeout,
    )
    try:
        introspection = await asyncio.wait_for(
            bus.introspect("org.freedesktop.DBus", "/org/freedesktop/DBus"),
            timeout=timeout,
        )
        proxy = bus.get_proxy_object(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            introspection,
        )
        iface: Any = proxy.get_interface("org.freedesktop.DBus")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            try:
                owned = await iface.call_name_has_owner(NOTIFICATIONS_BUS_NAME)
            except Exception:
                return False
            if bool(owned):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(NOTIFICATION_POLL_INTERVAL_SEC, remaining))
    finally:
        with contextlib.suppress(Exception):
            bus.disconnect()


def wait_for_notification_service(timeout: float = NOTIFICATION_WAIT_TIMEOUT_SEC) -> bool:
    """Waits up to `timeout` seconds for `org.freedesktop.Notifications` on the session bus."""
    if timeout <= 0:
        return False
    try:
        return bool(
            asyncio.run(
                asyncio.wait_for(
                    _async_wait_for_notification_service(timeout),
                    timeout=timeout + 0.25,
                )
            )
        )
    except Exception:
        return False


def auto_detect_electron_binary(cmd0: str) -> bool:
    """Detects Electron apps via `resources/app.asar`, `icudtl.dat`, or crashpad."""
    if not AUTO_DETECT_ELECTRON:
        return False
    resolved = shutil.which(cmd0) or cmd0
    try:
        binary = Path(resolved).resolve()
    except (OSError, RuntimeError):
        return False
    parent = binary.parent
    try:
        return (
            (parent / "resources" / "app.asar").exists()
            or (parent / "icudtl.dat").exists()
            or (parent / "chrome_crashpad_handler").exists()
        )
    except OSError:
        return False


def inject_chromium_flags(
    cmd: Sequence[str],
    *,
    chromium_binaries: Sequence[str] | None = None,
    extra_flags: Sequence[str] = CHROMIUM_EXTRA_FLAGS,
) -> list[str]:
    """Appends missing Chromium flags for Chromium/Electron binaries (`BUG-6`)."""
    app_cmd = list(cmd)
    if not app_cmd:
        return app_cmd
    binaries = CHROMIUM_BINARIES if chromium_binaries is None else chromium_binaries
    if not (
        is_chromium_binary(app_cmd[0], binaries)
        or auto_detect_electron_binary(app_cmd[0])
    ):
        return app_cmd
    existing = app_cmd[1:]
    for flag in extra_flags:
        prefix = flag.split("=", 1)[0]
        if any(arg == prefix or arg.startswith(prefix + "=") for arg in existing):
            continue
        app_cmd.append(flag)
    return app_cmd


def _should_shm_nudge(cmd0: str) -> bool:
    name = Path(cmd0).name.lower()
    for entry in ELECTRON_SHM_NUDGE_APPS:
        pattern = entry.lower()
        if pattern and (name == pattern or name.startswith(pattern)):
            return True
    return False


class _ShmNudgeController:
    """Background second-instance activation nudge for Electron `wl_shm` apps."""

    def __init__(
        self,
        cmd0: str,
        child_env: Mapping[str, str],
        primary_pid: int,
        *,
        delay: float | None = None,
    ) -> None:
        self._cmd0 = cmd0
        self._child_env = dict(child_env)
        self._primary_pid = primary_pid
        self._delay = ELECTRON_SHM_NUDGE_DELAY_SEC if delay is None else delay
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def cancel(self, *, join: bool = True) -> None:
        self._cancel_event.set()
        if join and self._thread is not None:
            self._thread.join(timeout=0.5)

    def _run(self) -> None:
        if self._cancel_event.wait(self._delay):
            return
        try:
            os.kill(self._primary_pid, 0)
        except OSError:
            return
        nudge_env = {
            key: value for key, value in self._child_env.items() if key != "DISPLAY"
        }
        with contextlib.suppress(OSError):
            subprocess.Popen(
                [self._cmd0],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=nudge_env,
            )


def _is_crashpad_process(pid: int) -> bool:
    comm = ""
    exe = ""
    with contextlib.suppress(OSError):
        comm = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace")
    with contextlib.suppress(OSError):
        exe = os.readlink(f"/proc/{pid}/exe")
    return "crashpad" in comm.lower() or "crashpad" in exe.lower()


def _should_skip_singleton_takeover(cmd0: str) -> bool:
    name = Path(cmd0).name.lower()
    if name in SINGLETON_SKIP_BINS:
        return True
    return name.startswith("python3.") or name.startswith("python2")


def _wait_status_to_exit_code(status: int) -> int:
    code = os.waitstatus_to_exitcode(status)
    if code < 0:
        code = 128 + abs(code)
    return code


def _list_direct_child_pids() -> list[int]:
    children_path = Path(f"/proc/{os.getpid()}/task/{os.getpid()}/children")
    try:
        raw = children_path.read_text(encoding="ascii")
    except OSError:
        return []
    return [int(tok) for tok in raw.split() if tok.isdigit()]


def _reap_all_nonblocking() -> None:
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        except InterruptedError:
            continue
        if pid == 0:
            return


def _terminate_lingering_children(
    *,
    term_timeout: float = 1.5,
    kill_timeout: float = 0.5,
    poll_interval: float = 0.05,
) -> None:
    _reap_all_nonblocking()
    pids = _list_direct_child_pids()
    if not pids:
        return
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + term_timeout
    while time.monotonic() < deadline:
        _reap_all_nonblocking()
        if not _list_direct_child_pids():
            _reap_all_nonblocking()
            return
        time.sleep(poll_interval)
    for pid in _list_direct_child_pids():
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    kill_deadline = time.monotonic() + kill_timeout
    while time.monotonic() < kill_deadline:
        _reap_all_nonblocking()
        if not _list_direct_child_pids():
            break
        time.sleep(poll_interval)
    _reap_all_nonblocking()


def _has_non_injected_user_args(args: Sequence[str]) -> bool:
    for arg in args:
        if arg.startswith("--ozone-platform=") or arg.startswith("--password-store="):
            continue
        return True
    return False


def _reactivate_running_instance(cmd0: str, env: Mapping[str, str]) -> None:
    reactivate_env = {key: value for key, value in env.items() if key != "DISPLAY"}
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [cmd0],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=reactivate_env,
            timeout=5.0,
            check=False,
        )


def _run_inner_command(
    app_cmd: Sequence[str],
    env: MutableMapping[str, str],
    wayland_display: str,
    *,
    no_gpu: bool = True,
) -> int:
    baseline_excluded_pids: set[int] = get_ancestor_pids()
    if wayland_display:
        baseline_excluded_pids.update(
            find_wayland_display_holders(
                wayland_display,
                exclude_pids=baseline_excluded_pids,
            )
        )
    try:
        proc = subprocess.Popen(
            list(app_cmd),
            stdin=subprocess.DEVNULL,
            env=dict(env),
        )
    except OSError as exc:
        print(f"[ERROR] Failed to launch guest command {app_cmd[0]!r}: {exc}", file=sys.stderr)
        return 127
    primary_pid = proc.pid
    start_wall = time.monotonic()
    primary_rc: int | None = None
    primary_duration: float | None = None
    stop_signal: int | None = None
    final_rc: int | None = None
    nudge: _ShmNudgeController | None = None
    if no_gpu and _should_shm_nudge(app_cmd[0]):
        nudge = _ShmNudgeController(app_cmd[0], env, primary_pid)
        nudge.start()

    def forward_signal(signum: int, _frame: object) -> None:
        nonlocal stop_signal
        if stop_signal is None:
            stop_signal = signum
        targets = {primary_pid}
        targets.update(_list_direct_child_pids())
        for pid in targets:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGTERM)

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, forward_signal)
    signal.signal(signal.SIGTERM, forward_signal)
    try:
        while primary_rc is None:
            try:
                pid, status = os.waitpid(-1, 0)
            except InterruptedError:
                continue
            except ChildProcessError:
                primary_rc = _normalize_returncode(proc.wait())
                primary_duration = time.monotonic() - start_wall
                if nudge is not None:
                    nudge.cancel(join=False)
                break
            if pid == primary_pid:
                primary_rc = _wait_status_to_exit_code(status)
                primary_duration = time.monotonic() - start_wall
                if nudge is not None:
                    nudge.cancel(join=False)
        duration = (
            primary_duration
            if primary_duration is not None
            else (time.monotonic() - start_wall)
        )
        if (
            stop_signal is None
            and primary_rc == 0
            and duration < FAST_FORK_THRESHOLD_SEC
            and _should_shm_nudge(app_cmd[0])
            and not _has_non_injected_user_args(app_cmd[1:])
        ):
            runtime_dir = Path(env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
            if has_other_live_wayport_instance(
                app_cmd[0],
                current_instance_id=env.get("WAYPORT_INSTANCE_ID", ""),
                runtime_dir=runtime_dir,
                exclude_pids=baseline_excluded_pids | {os.getpid(), os.getppid()},
            ):
                _reactivate_running_instance(app_cmd[0], env)
        if stop_signal is not None:
            _terminate_lingering_children()
            final_rc = primary_rc if primary_rc != 0 else 128 + stop_signal
        elif duration >= FAST_FORK_THRESHOLD_SEC or primary_rc != 0:
            _terminate_lingering_children()
            final_rc = primary_rc
        else:
            # Fast fork-and-exit with rc=0: wait for reparented subreaper children.
            crashpad_only_remaining = False
            while stop_signal is None:
                child_pids = _list_direct_child_pids()
                if child_pids and all(_is_crashpad_process(pid) for pid in child_pids):
                    _terminate_lingering_children()
                    crashpad_only_remaining = True
                    break
                try:
                    os.waitpid(-1, 0)
                except InterruptedError:
                    continue
                except ChildProcessError:
                    break
            if stop_signal is not None:
                _terminate_lingering_children()
                final_rc = 128 + stop_signal
            elif crashpad_only_remaining:
                final_rc = primary_rc
            else:
                # Zero direct children: support D-Bus-activated apps spawned outside our tree.
                while wayland_display and stop_signal is None:
                    holders = find_wayland_display_holders(
                        wayland_display,
                        exclude_pids=baseline_excluded_pids | {os.getpid(), os.getppid()},
                    )
                    if not holders:
                        break
                    time.sleep(DBUS_ACTIVATION_POLL_INTERVAL_SEC)
                _terminate_lingering_children()
                final_rc = 128 + stop_signal if stop_signal is not None else primary_rc
    finally:
        if nudge is not None:
            nudge.cancel()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if proc.returncode is None:
            proc.returncode = (
                final_rc if final_rc is not None else (primary_rc if primary_rc is not None else 0)
            )
    return final_rc


class _UnixToVsockBridge:
    """Temporary AF_UNIX -> AF_VSOCK bridge for legacy guests without `waypipe --vsock`."""

    def __init__(
        self,
        sock_path: Path,
        listener: socket.socket,
        stop_event: threading.Event,
    ) -> None:
        self.sock_path = sock_path
        self.listener = listener
        self.stop_event = stop_event
        self.thread: threading.Thread | None = None
        self._bridges_lock = threading.Lock()
        self._bridges: list[SocketStreamBridge] = []

    def add_bridge(self, bridge: SocketStreamBridge) -> bool:
        with self._bridges_lock:
            if self.stop_event.is_set():
                return False
            self._bridges.append(bridge)
            return True

    def close(self) -> None:
        self.stop_event.set()
        with contextlib.suppress(OSError):
            self.listener.close()
        if self.thread is not None:
            self.thread.join(timeout=1.0)
        with self._bridges_lock:
            bridges = list(self._bridges)
            self._bridges.clear()
        for bridge in bridges:
            bridge.close()
        for bridge in bridges:
            bridge.join(timeout=1.0)
        with contextlib.suppress(OSError):
            self.sock_path.unlink(missing_ok=True)


def _start_unix_to_vsock_bridge(
    runtime_dir: Path,
    vsock_port: int,
    *,
    cid: int = VMADDR_CID_HOST,
    vsock_socket_factory: Callable[[], socket.socket] | None = None,
) -> _UnixToVsockBridge:
    with contextlib.suppress(OSError):
        runtime_dir.mkdir(parents=True, exist_ok=True)
    sock_path = runtime_dir / f"wayport-vsock-{os.getpid()}-{secrets.token_hex(4)}.sock"
    with contextlib.suppress(OSError):
        sock_path.unlink(missing_ok=True)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(sock_path))
    with contextlib.suppress(OSError):
        os.chmod(sock_path, 0o600)
    listener.listen(8)
    stop_event = threading.Event()
    bridge_manager = _UnixToVsockBridge(sock_path, listener, stop_event)

    def serve_connection(conn: socket.socket) -> None:
        try:
            if vsock_socket_factory is not None:
                vsock = vsock_socket_factory()
            else:
                vsock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        except OSError as exc:
            print(f"[WAYPORT-WARN] AF_VSOCK unavailable for guest bridge: {exc}", file=sys.stderr)
            with contextlib.suppress(OSError):
                conn.close()
            return
        try:
            vsock.connect(cast(Any, (cid, vsock_port)))
        except OSError as exc:
            print(
                f"[WAYPORT-WARN] Failed to connect AF_VSOCK CID {cid} port {vsock_port}: {exc}",
                file=sys.stderr,
            )
            for sock in (conn, vsock):
                with contextlib.suppress(OSError):
                    sock.close()
            return
        bridge = SocketStreamBridge(vsock, conn)
        if bridge_manager.add_bridge(bridge):
            bridge.start()
        else:
            bridge.close()

    def serve() -> None:
        while not stop_event.is_set():
            try:
                ready, _, _ = select.select([listener], [], [], 0.25)
            except (OSError, ValueError):
                break
            if not ready:
                continue
            try:
                conn, _addr = listener.accept()
            except OSError:
                break
            serve_connection(conn)

    thread = threading.Thread(target=serve, daemon=True)
    bridge_manager.thread = thread
    thread.start()
    return bridge_manager


def _build_inner_flags(
    *,
    compression: CompressionMode,
    no_gpu: bool,
    expect_tray: bool,
    enable_portal_routing: bool,
    enable_singleton_takeover: bool,
    vulkan_use_lvp: bool,
    guest_locale: str,
    debug: bool,
) -> list[str]:
    flags: list[str] = ["-c", compression, "--no-gpu" if no_gpu else "--gpu"]
    if expect_tray:
        flags.append("--expect-tray")
    flags.append("--portal-routing" if enable_portal_routing else "--no-portal-routing")
    flags.append(
        "--singleton-takeover" if enable_singleton_takeover else "--no-singleton-takeover"
    )
    flags.append("--vulkan-lvp" if vulkan_use_lvp else "--no-vulkan-lvp")
    flags.extend(["--guest-locale", guest_locale])
    if debug:
        flags.append("--debug")
    return flags


def _run_outer(
    *,
    cmd: Sequence[str],
    vsock_port: int | None,
    unix_sock: str | None,
    compression: CompressionMode,
    no_gpu: bool,
    expect_tray: bool,
    enable_portal_routing: bool,
    enable_singleton_takeover: bool,
    vulkan_use_lvp: bool,
    guest_locale: str,
    debug: bool,
) -> int:
    env = os.environ
    runtime_dir = _ensure_guest_env_defaults(env)
    waypipe_bin = "waypipe"
    wp_args: list[str] = [waypipe_bin]
    fallback_bridge: _UnixToVsockBridge | None = None
    proc: subprocess.Popen[bytes] | None = None
    try:
        if vsock_port is not None:
            if _waypipe_supports_vsock(waypipe_bin):
                wp_args.extend(["--vsock", "-s", str(vsock_port)])
            else:
                fallback_bridge = _start_unix_to_vsock_bridge(runtime_dir, vsock_port)
                wp_args.extend(["-s", str(fallback_bridge.sock_path)])
        elif unix_sock is not None:
            wp_args.extend(["-s", unix_sock])
        wp_args.extend(["-c", compression])
        if no_gpu:
            wp_args.append("--no-gpu")
        inner_flags = _build_inner_flags(
            compression=compression,
            no_gpu=no_gpu,
            expect_tray=expect_tray,
            enable_portal_routing=enable_portal_routing,
            enable_singleton_takeover=enable_singleton_takeover,
            vulkan_use_lvp=vulkan_use_lvp,
            guest_locale=guest_locale,
            debug=debug,
        )
        wp_args.extend(
            [
                "server",
                "--",
                *_resolve_self_wayport_cmd(),
                "guest",
                "wrapper",
                "--inner",
                *inner_flags,
                "--",
                *cmd,
            ]
        )
        if debug:
            print(f"[WAYPORT-DEBUG] Launching guest waypipe: {wp_args!r}", file=sys.stderr)
        proc = subprocess.Popen(wp_args, env=dict(env))
    except OSError as exc:
        print(f"[ERROR] Failed to launch waypipe: {exc}", file=sys.stderr)
        if fallback_bridge is not None:
            fallback_bridge.close()
        return 1

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)

    def forward_signal(signum: int, _frame: object) -> None:
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.send_signal(signum)

    signal.signal(signal.SIGINT, forward_signal)
    signal.signal(signal.SIGTERM, forward_signal)
    try:
        rc = proc.wait()
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if fallback_bridge is not None:
            fallback_bridge.close()
    return _normalize_returncode(rc)


def _run_inner(
    *,
    cmd: Sequence[str],
    no_gpu: bool,
    expect_tray: bool,
    enable_portal_routing: bool,
    enable_singleton_takeover: bool,
    vulkan_use_lvp: bool,
    guest_locale: str,
    debug: bool,
) -> int:
    set_child_subreaper()
    runtime_dir = _ensure_guest_env_defaults(os.environ)
    child_env: dict[str, str] = dict(os.environ)
    _apply_locale(child_env, guest_locale)
    if vulkan_use_lvp:
        _configure_vulkan_lvp(child_env)
    _apply_session_env(child_env)
    wayland_display = child_env.get("WAYLAND_DISPLAY", "")
    lease: PortalSessionLease | None = None
    try:
        if enable_portal_routing and wayland_display:
            try:
                lease = setup_portal_routing(
                    wayland_display=wayland_display,
                    runtime_dir=runtime_dir,
                    config_home=_resolve_config_home(child_env),
                    pid=os.getpid(),
                )
            except OSError as exc:
                print(f"[WAYPORT-WARN] Portal routing setup failed: {exc}", file=sys.stderr)
        ancestor_pids = get_ancestor_pids()
        if enable_singleton_takeover and not _should_skip_singleton_takeover(cmd[0]):
            takeover_conflicting_singletons(
                cmd[0],
                current_wayland_display=wayland_display,
                runtime_dir=runtime_dir,
                exclude_pids=ancestor_pids,
            )
        if expect_tray:
            if debug:
                print(
                    "[WAYPORT-DEBUG] Waiting for org.freedesktop.Notifications owner",
                    file=sys.stderr,
                )
            wait_for_notification_service(NOTIFICATION_WAIT_TIMEOUT_SEC)
        app_cmd = inject_chromium_flags(cmd)
        return _run_inner_command(app_cmd, child_env, wayland_display, no_gpu=no_gpu)
    finally:
        if lease is not None:
            try:
                lease.close()
            except OSError as exc:
                print(
                    f"[WAYPORT-WARN] Portal routing cleanup failed: {exc}",
                    file=sys.stderr,
                )


def run_guest_wrapper(
    *,
    cmd: Sequence[str],
    vsock_port: int | None = None,
    unix_sock: str | None = None,
    inner: bool = False,
    compression: CompressionMode = "none",
    no_gpu: bool = True,
    expect_tray: bool = False,
    enable_portal_routing: bool = True,
    enable_singleton_takeover: bool = True,
    vulkan_use_lvp: bool = True,
    guest_locale: str = "C.UTF-8",
    debug: bool = False,
) -> int:
    """Runs the guest wrapper in outer waypipe mode or inner guest mode."""
    command = list(cmd)
    if inner or (vsock_port is None and unix_sock is None):
        if not command:
            print(
                "[ERROR] No guest command provided to wayport-wrapper --inner.",
                file=sys.stderr,
            )
            return 1
        return _run_inner(
            cmd=command,
            no_gpu=no_gpu,
            expect_tray=expect_tray,
            enable_portal_routing=enable_portal_routing,
            enable_singleton_takeover=enable_singleton_takeover,
            vulkan_use_lvp=vulkan_use_lvp,
            guest_locale=guest_locale,
            debug=debug,
        )
    if not command:
        print("[ERROR] No guest command provided to wayport-wrapper.", file=sys.stderr)
        return 1
    return _run_outer(
        cmd=command,
        vsock_port=vsock_port,
        unix_sock=unix_sock,
        compression=compression,
        no_gpu=no_gpu,
        expect_tray=expect_tray,
        enable_portal_routing=enable_portal_routing,
        enable_singleton_takeover=enable_singleton_takeover,
        vulkan_use_lvp=vulkan_use_lvp,
        guest_locale=guest_locale,
        debug=debug,
    )
