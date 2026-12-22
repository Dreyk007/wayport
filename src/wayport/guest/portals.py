# SPDX-License-Identifier: GPL-3.0-or-later
"""Multi-session-safe xdg-desktop-portal routing and portals.conf backup (`BUG-8`)."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import secrets
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

MANAGED_MARKER = "# Managed by wayport"
MANAGED_HEADER = "# Managed by wayport — do not edit while sessions are active"
MANAGED_PORTALS_CONF = (
    f"{MANAGED_HEADER}\n"
    "[preferred]\n"
    "default=kde\n"
    "org.freedesktop.impl.portal.FileChooser=kde\n"
    "org.freedesktop.impl.portal.Settings=kde\n"
    "org.freedesktop.impl.portal.Secret=kwallet\n"
    "org.freedesktop.impl.portal.Inhibit=none\n"
    "org.freedesktop.impl.portal.Notification=none\n"
    "org.freedesktop.impl.portal.Background=none\n"
    "org.freedesktop.impl.portal.GlobalShortcuts=none\n"
)
PORTAL_ACTIVATION_ENV: tuple[tuple[str, str], ...] = (
    ("WAYLAND_DISPLAY", "wayland-host"),
    ("XDG_SESSION_TYPE", "wayland"),
    ("QT_QPA_PLATFORM", "wayland;offscreen"),
    ("QT_QPA_PLATFORMTHEME", "kde"),
    ("QT_WAYLAND_RECONNECT", "1"),
    ("XDG_CURRENT_DESKTOP", "KDE"),
    ("KDE_SESSION_VERSION", "6"),
)
PORTAL_SERVICE_ENV = tuple(
    f'Environment="{key}={value}"' for key, value in PORTAL_ACTIVATION_ENV
)
PORTAL_SERVICE_OVERRIDE = "[Service]\n" + "\n".join(PORTAL_SERVICE_ENV) + "\n"
PORTAL_READY_TIMEOUT_SEC = 2.0
PORTAL_READY_CHECK_TIMEOUT_SEC = 0.5
PORTAL_READY_POLL_INTERVAL_SEC = 0.1
XDG_PORTAL_SERVICE = "xdg-desktop-portal.service"
KDE_PORTAL_SERVICE = "plasma-xdg-desktop-portal-kde.service"

RunSystemctl = Callable[..., subprocess.CompletedProcess[str]]
RunDbusUpdateEnv = Callable[..., subprocess.CompletedProcess[str]]


def _default_run_systemctl(
    *args: str,
    timeout: float = 3.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["systemctl", "--user", *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def _default_run_dbus_update_env(
    *args: str,
    timeout: float = 3.0,
) -> subprocess.CompletedProcess[str]:
    cmd = ["dbus-update-activation-environment", *args]
    binary = shutil.which("dbus-update-activation-environment")
    if binary is None:
        return subprocess.CompletedProcess(
            cmd,
            127,
            "",
            "dbus-update-activation-environment not found",
        )
    try:
        return subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def _noop_dbus_update_env(
    *args: str,
    **_kwargs: object,
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        ["dbus-update-activation-environment", *args],
        0,
        "",
        "",
    )


def _always_ready_check() -> bool:
    return True


def _always_ready_wait(timeout: float = PORTAL_READY_TIMEOUT_SEC) -> bool:
    del timeout
    return True


def _session_bus_address() -> str | None:
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
    if address:
        return address
    candidate = Path(f"/run/user/{os.getuid()}/bus")
    try:
        st = os.stat(candidate)
    except OSError:
        return None
    if stat.S_ISSOCK(st.st_mode):
        return f"unix:path={candidate}"
    return None


async def _async_probe_file_chooser_portal(timeout: float, *, poll: bool) -> bool:
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    bus_address = _session_bus_address()
    try:
        bus = await asyncio.wait_for(
            MessageBus(bus_type=BusType.SESSION, bus_address=bus_address).connect(),
            timeout=max(0.05, deadline - loop.time()),
        )
    except Exception:
        return False
    try:
        while True:
            message = Message(
                destination="org.freedesktop.portal.Desktop",
                path="/org/freedesktop/portal/desktop",
                interface="org.freedesktop.DBus.Properties",
                member="Get",
                signature="ss",
                body=["org.freedesktop.portal.FileChooser", "version"],
            )
            remaining = max(0.01, deadline - loop.time())
            reply: Any = None
            try:
                reply = await asyncio.wait_for(bus.call(message), timeout=remaining)
            except Exception:
                reply = None
            if reply is not None and reply.message_type == MessageType.METHOD_RETURN:
                return True
            if not poll:
                return False
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(PORTAL_READY_POLL_INTERVAL_SEC, remaining))
    except Exception:
        return False
    finally:
        with contextlib.suppress(Exception):
            bus.disconnect()


def _default_check_portal_ready() -> bool:
    timeout = PORTAL_READY_CHECK_TIMEOUT_SEC
    try:
        return bool(
            asyncio.run(
                asyncio.wait_for(
                    _async_probe_file_chooser_portal(timeout, poll=False),
                    timeout=timeout + 0.25,
                )
            )
        )
    except Exception:
        return False


def _default_wait_portal_ready(timeout: float = PORTAL_READY_TIMEOUT_SEC) -> bool:
    if timeout <= 0:
        return False
    try:
        return bool(
            asyncio.run(
                asyncio.wait_for(
                    _async_probe_file_chooser_portal(timeout, poll=True),
                    timeout=timeout + 0.25,
                )
            )
        )
    except Exception:
        return False


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _read_text_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _display_target(runtime_dir: Path, wayland_display: str) -> Path:
    display_path = Path(wayland_display)
    if display_path.is_absolute():
        return display_path
    return runtime_dir / wayland_display


def _read_symlink_target(link_path: Path) -> Path | None:
    try:
        raw = os.readlink(link_path)
    except OSError:
        return None
    return Path(raw)


def _is_unix_socket(path: Path) -> bool:
    try:
        st = os.stat(path)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode)


def _atomic_symlink(link_path: Path, target: Path) -> None:
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / (
        f".{link_path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    with contextlib.suppress(OSError):
        tmp_link.unlink(missing_ok=True)
    os.symlink(str(target), str(tmp_link))
    try:
        os.replace(tmp_link, link_path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp_link.unlink(missing_ok=True)
        raise


class PortalSessionLease:
    """Context manager managing one wayport session's portal routing lease."""

    def __init__(
        self,
        *,
        wayland_display: str,
        runtime_dir: Path,
        config_home: Path,
        pid: int | None = None,
        run_systemctl: RunSystemctl | None = None,
        run_dbus_update_env: RunDbusUpdateEnv | None = None,
        check_portal_ready: Callable[[], bool] | None = None,
        wait_portal_ready: Callable[[float], bool] | None = None,
    ) -> None:
        self.wayland_display = wayland_display
        self.runtime_dir = Path(runtime_dir)
        self.config_home = Path(config_home)
        self.pid = os.getpid() if pid is None else int(pid)
        injected_systemctl = run_systemctl is not None
        self._run_systemctl = (
            run_systemctl if run_systemctl is not None else _default_run_systemctl
        )
        if run_dbus_update_env is not None:
            self._run_dbus_update_env = run_dbus_update_env
        elif injected_systemctl:
            self._run_dbus_update_env = _noop_dbus_update_env
        else:
            self._run_dbus_update_env = _default_run_dbus_update_env
        if check_portal_ready is not None:
            self._check_portal_ready = check_portal_ready
        elif injected_systemctl:
            self._check_portal_ready = _always_ready_check
        else:
            self._check_portal_ready = _default_check_portal_ready
        if wait_portal_ready is not None:
            self._wait_portal_ready = wait_portal_ready
        elif injected_systemctl:
            self._wait_portal_ready = _always_ready_wait
        else:
            self._wait_portal_ready = _default_wait_portal_ready
        self.lease_dir = self.runtime_dir / "wayport" / "portal-sessions"
        self.lock_file = self.runtime_dir / "wayport" / "portal-sessions.lock"
        self.wayland_host = self.runtime_dir / "wayland-host"
        self.portal_dir = self.config_home / "xdg-desktop-portal"
        self.portal_conf = self.portal_dir / "portals.conf"
        self.portal_backup = self.portal_dir / "portals.conf.wayport-bak"
        self.override_dir = (
            self.config_home / "systemd" / "user" / "xdg-desktop-portal.service.d"
        )
        self.override_path = self.override_dir / "wayport.conf"
        self.backend_override_dir = (
            self.config_home
            / "systemd"
            / "user"
            / "plasma-xdg-desktop-portal-kde.service.d"
        )
        self.backend_override_path = self.backend_override_dir / "wayport.conf"
        self._active = False
        self._closed = False

    def __enter__(self) -> PortalSessionLease:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    @contextlib.contextmanager
    def _exclusive_lock(self) -> Iterator[None]:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        locked = False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
            yield
        finally:
            if locked:
                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)

    def _call_systemctl(self, *args: str, timeout: float = 3.0) -> None:
        with contextlib.suppress(Exception):
            self._run_systemctl(*args, timeout=timeout)

    def _call_dbus_update_env(self, *args: str) -> None:
        with contextlib.suppress(Exception):
            self._run_dbus_update_env(*args)

    def _write_override_if_changed(self, path: Path) -> bool:
        existing = _read_text_optional(path)
        if existing == PORTAL_SERVICE_OVERRIDE:
            return False
        try:
            _atomic_write_text(path, PORTAL_SERVICE_OVERRIDE)
        except OSError:
            return False
        return True

    def _write_lease_file(self) -> None:
        payload = json.dumps(
            {"pid": self.pid, "wayland_display": self.wayland_display},
            separators=(",", ":"),
        )
        _atomic_write_text(self.lease_dir / f"{self.pid}.json", payload)

    def _iter_lease_files(self) -> list[tuple[int, Path]]:
        try:
            entries = list(self.lease_dir.glob("*.json"))
        except OSError:
            return []
        result: list[tuple[int, Path]] = []
        for path in entries:
            stem = path.stem
            if stem.isdigit():
                result.append((int(stem), path))
        result.sort(key=lambda item: item[0])
        return result

    def _prune_stale_leases(self) -> None:
        for lease_pid, path in self._iter_lease_files():
            if lease_pid == self.pid:
                continue
            if not _is_pid_alive(lease_pid):
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)

    def _live_sessions(self, *, exclude_pid: int | None = None) -> list[tuple[int, str]]:
        self._prune_stale_leases()
        sessions: list[tuple[int, str]] = []
        for lease_pid, path in self._iter_lease_files():
            if exclude_pid is not None and lease_pid == exclude_pid:
                continue
            if not _is_pid_alive(lease_pid):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            display = data.get("wayland_display")
            if isinstance(display, str):
                sessions.append((lease_pid, display))
        sessions.sort(key=lambda item: item[0])
        return sessions

    def acquire(self) -> None:
        if self._active:
            return
        with self._exclusive_lock():
            if self._active:
                return
            self.lease_dir.mkdir(parents=True, exist_ok=True)
            self._prune_stale_leases()
            self._write_lease_file()

            target = _display_target(self.runtime_dir, self.wayland_display)
            previous_target = _read_symlink_target(self.wayland_host)
            live_targets = {
                _display_target(self.runtime_dir, disp)
                for _pid, disp in self._live_sessions()
                if disp
            }
            keep_existing_target = (
                previous_target is not None
                and _is_unix_socket(previous_target)
                and previous_target in live_targets
            )
            if keep_existing_target:
                wayland_host_changed = False
            else:
                wayland_host_changed = previous_target != target
                with contextlib.suppress(OSError):
                    _atomic_symlink(self.wayland_host, target)

            self.portal_dir.mkdir(parents=True, exist_ok=True)
            existing_conf = _read_text_optional(self.portal_conf)
            if (
                existing_conf is not None
                and MANAGED_MARKER not in existing_conf
                and not self.portal_backup.exists()
            ):
                with contextlib.suppress(OSError):
                    shutil.copy2(self.portal_conf, self.portal_backup)
            conf_changed = existing_conf != MANAGED_PORTALS_CONF
            if conf_changed:
                try:
                    _atomic_write_text(self.portal_conf, MANAGED_PORTALS_CONF)
                except OSError:
                    conf_changed = False

            override_changed = self._write_override_if_changed(self.override_path)
            backend_override_changed = self._write_override_if_changed(
                self.backend_override_path
            )

            config_or_target_changed = (
                wayland_host_changed
                or conf_changed
                or override_changed
                or backend_override_changed
            )
            portal_ready = (
                False if config_or_target_changed else self._check_portal_ready()
            )
            if config_or_target_changed or not portal_ready:
                env_assignments = [
                    f"{key}={value}" for key, value in PORTAL_ACTIVATION_ENV
                ]
                self._call_systemctl("unmask", XDG_PORTAL_SERVICE, KDE_PORTAL_SERVICE)
                self._call_systemctl("set-environment", *env_assignments)
                self._call_dbus_update_env("--systemd", *env_assignments)
                if override_changed or backend_override_changed:
                    self._call_systemctl("daemon-reload")
                self._call_systemctl(
                    "restart",
                    KDE_PORTAL_SERVICE,
                    XDG_PORTAL_SERVICE,
                    timeout=5.0,
                )
                self._wait_portal_ready(PORTAL_READY_TIMEOUT_SEC)

            self._active = True

    def close(self) -> None:
        if self._closed:
            return
        with self._exclusive_lock():
            if self._closed:
                return
            self._closed = True
            if not self._active:
                return
            self._active = False
            lease_file = self.lease_dir / f"{self.pid}.json"
            with contextlib.suppress(OSError):
                lease_file.unlink(missing_ok=True)

            survivors = self._live_sessions(exclude_pid=self.pid)
            my_target = _display_target(self.runtime_dir, self.wayland_display)
            current_target = _read_symlink_target(self.wayland_host)
            if survivors:
                new_target: Path | None = None
                for _survivor_pid, display in survivors:
                    if display:
                        new_target = _display_target(self.runtime_dir, display)
                        break
                for _survivor_pid, display in survivors:
                    if not display:
                        continue
                    candidate = _display_target(self.runtime_dir, display)
                    if _is_unix_socket(candidate):
                        new_target = candidate
                        break
                if new_target is None:
                    repoint_needed = False
                elif current_target is None or current_target == my_target:
                    repoint_needed = True
                else:
                    repoint_needed = _is_unix_socket(new_target) and not _is_unix_socket(
                        current_target
                    )
                repointed = False
                if repoint_needed and new_target is not None:
                    try:
                        _atomic_symlink(self.wayland_host, new_target)
                        repointed = True
                    except OSError:
                        repointed = False
                if repointed:
                    self._call_systemctl(
                        "restart",
                        KDE_PORTAL_SERVICE,
                        XDG_PORTAL_SERVICE,
                        timeout=5.0,
                    )
                    self._wait_portal_ready(PORTAL_READY_TIMEOUT_SEC)
                return

            try:
                if self.wayland_host.is_symlink():
                    self.wayland_host.unlink(missing_ok=True)
            except OSError:
                pass

            if self.portal_backup.exists():
                with contextlib.suppress(OSError):
                    os.replace(self.portal_backup, self.portal_conf)
            else:
                current_conf = _read_text_optional(self.portal_conf)
                if current_conf is not None and MANAGED_MARKER in current_conf:
                    with contextlib.suppress(OSError):
                        self.portal_conf.unlink(missing_ok=True)

            override_removed = False
            for override_path in (self.override_path, self.backend_override_path):
                if override_path.exists():
                    with contextlib.suppress(OSError):
                        override_path.unlink()
                        override_removed = True
            for override_dir in (self.override_dir, self.backend_override_dir):
                with contextlib.suppress(OSError):
                    override_dir.rmdir()

            local_wayland = self.runtime_dir / "wayland-0"
            local_wayland_active = (
                not local_wayland.is_symlink() and _is_unix_socket(local_wayland)
            )
            if local_wayland_active:
                if override_removed:
                    self._call_systemctl("daemon-reload")
                self._call_systemctl("unset-environment", "QT_WAYLAND_RECONNECT")
                self._call_systemctl(
                    "set-environment",
                    "WAYLAND_DISPLAY=wayland-0",
                    "QT_QPA_PLATFORM=wayland",
                )
                self._call_dbus_update_env(
                    "--systemd",
                    "WAYLAND_DISPLAY=wayland-0",
                    "QT_QPA_PLATFORM=wayland",
                )
                self._call_systemctl(
                    "try-restart",
                    KDE_PORTAL_SERVICE,
                    XDG_PORTAL_SERVICE,
                    timeout=5.0,
                )
            else:
                if override_removed:
                    self._call_systemctl("daemon-reload")
                self._call_systemctl(
                    "unset-environment",
                    *(key for key, _value in PORTAL_ACTIVATION_ENV),
                )
                self._call_dbus_update_env(
                    "WAYLAND_DISPLAY=",
                    "QT_QPA_PLATFORM=wayland;offscreen",
                )
                self._call_systemctl(
                    "stop",
                    KDE_PORTAL_SERVICE,
                    XDG_PORTAL_SERVICE,
                    timeout=5.0,
                )


def setup_portal_routing(
    *,
    wayland_display: str,
    runtime_dir: Path,
    config_home: Path,
    pid: int | None = None,
    run_systemctl: RunSystemctl | None = None,
    run_dbus_update_env: RunDbusUpdateEnv | None = None,
    check_portal_ready: Callable[[], bool] | None = None,
    wait_portal_ready: Callable[[float], bool] | None = None,
) -> PortalSessionLease:
    """Creates and acquires a `PortalSessionLease` for `wayland_display`."""
    lease = PortalSessionLease(
        wayland_display=wayland_display,
        runtime_dir=runtime_dir,
        config_home=config_home,
        pid=pid,
        run_systemctl=run_systemctl,
        run_dbus_update_env=run_dbus_update_env,
        check_portal_ready=check_portal_ready,
        wait_portal_ready=wait_portal_ready,
    )
    lease.acquire()
    return lease
