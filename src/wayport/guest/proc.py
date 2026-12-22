# SPDX-License-Identifier: GPL-3.0-or-later
"""Zero-fork Linux `/proc` inspection helpers and child-subreaper support."""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import os
import signal
import stat
import sys
import time
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import dataclass
from pathlib import Path

from wayport.constants import CHROMIUM_BINARIES, IGNORED_GUEST_PROCS

PR_SET_CHILD_SUBREAPER = 36


def set_child_subreaper() -> bool:
    """Marks the current Linux process as a child subreaper (`PERF-1`)."""
    if not sys.platform.startswith("linux"):
        return False
    libc: ctypes.CDLL | None = None
    for candidate in ("libc.so.6", ctypes.util.find_library("c")):
        if not candidate:
            continue
        try:
            libc = ctypes.CDLL(candidate, use_errno=True)
            break
        except OSError:
            continue
    if libc is None:
        return False
    try:
        prctl = libc.prctl
        prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        prctl.restype = ctypes.c_int
        rc = int(prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0))
    except (OSError, AttributeError):
        return False
    return rc == 0


@dataclass(frozen=True)
class ProcInfo:
    """Snapshot of one `/proc/<pid>` entry."""

    pid: int
    uid: int
    comm: str
    exe_name: str
    cmdline: tuple[str, ...]
    environ: dict[str, str]


def read_proc_environ(pid: int, *, proc_root: Path = Path("/proc")) -> dict[str, str]:
    """Reads and parses `<proc_root>/<pid>/environ` into a `KEY=VALUE` mapping."""
    env_path = proc_root / str(pid) / "environ"
    try:
        raw = env_path.read_bytes()
    except OSError:
        return {}
    result: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry or b"=" not in entry:
            continue
        key_raw, _, value_raw = entry.partition(b"=")
        if not key_raw:
            continue
        key = key_raw.decode("utf-8", errors="replace")
        value = value_raw.decode("utf-8", errors="replace")
        result[key] = value
    return result


def _read_ppid(pid: int, *, proc_root: Path = Path("/proc")) -> int | None:
    status_path = proc_root / str(pid) / "status"
    try:
        content = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in content.splitlines():
        if not line.startswith("PPid:"):
            continue
        raw = line[len("PPid:"):].strip()
        try:
            return int(raw)
        except ValueError:
            return None
    return None


def get_ancestor_pids(
    pid: int | None = None,
    *,
    proc_root: Path = Path("/proc"),
) -> set[int]:
    """Returns the PID ancestor chain by walking `<proc_root>/<pid>/status` PPid lines."""
    start = os.getpid() if pid is None else pid
    ancestors: set[int] = set()
    if start > 0:
        ancestors.add(start)
    cur = start
    while cur > 1 and len(ancestors) < 64:
        ppid = _read_ppid(cur, proc_root=proc_root)
        if ppid is None or ppid <= 1 or ppid in ancestors:
            break
        ancestors.add(ppid)
        cur = ppid
    if pid is None and proc_root == Path("/proc"):
        own_parent = os.getppid()
        if own_parent > 0:
            ancestors.add(own_parent)
    return ancestors


def _read_comm(pid_dir: Path) -> str:
    try:
        return (pid_dir / "comm").read_bytes().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_cmdline(pid_dir: Path) -> tuple[str, ...]:
    try:
        raw = (pid_dir / "cmdline").read_bytes()
    except OSError:
        return ()
    if not raw:
        return ()
    parts = [part for part in raw.split(b"\x00") if part]
    return tuple(part.decode("utf-8", errors="replace") for part in parts)


def _read_exe_name(pid_dir: Path, cmdline: tuple[str, ...]) -> str:
    try:
        target = os.readlink(pid_dir / "exe")
    except OSError:
        target = ""
    if target:
        deleted_suffix = " (deleted)"
        if target.endswith(deleted_suffix):
            target = target[: -len(deleted_suffix)]
        name = Path(target).name
        if name:
            return name
    if cmdline:
        name = Path(cmdline[0]).name
        if name:
            return name
    return ""


def iter_user_processes(
    *,
    uid: int | None = None,
    exclude_pids: Set[int] = frozenset(),
    proc_root: Path = Path("/proc"),
) -> Iterator[ProcInfo]:
    """Iterates numeric `/proc/<pid>` entries owned by `uid` without spawning forks."""
    target_uid = os.getuid() if uid is None else uid
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in exclude_pids:
            continue
        try:
            st = entry.stat(follow_symlinks=True)
        except OSError:
            continue
        if st.st_uid != target_uid:
            continue
        pid_dir = proc_root / name
        comm = _read_comm(pid_dir)
        cmdline = _read_cmdline(pid_dir)
        exe_name = _read_exe_name(pid_dir, cmdline)
        environ = read_proc_environ(pid, proc_root=proc_root)
        yield ProcInfo(
            pid=pid,
            uid=st.st_uid,
            comm=comm,
            exe_name=exe_name,
            cmdline=cmdline,
            environ=environ,
        )


def _matches_ignored(info: ProcInfo, ignored_procs: Set[str]) -> bool:
    return info.comm in ignored_procs or info.exe_name in ignored_procs


def _is_waypipe_or_wayport_helper(info: ProcInfo) -> bool:
    names = [info.exe_name, info.comm]
    if info.cmdline:
        names.append(Path(info.cmdline[0]).name)
    for name in names:
        lowered = name.lower()
        if lowered.startswith("waypipe") or lowered.startswith("wayport"):
            return True
    return False


def find_wayland_display_holders(
    wayland_display: str,
    *,
    uid: int | None = None,
    exclude_pids: Set[int] = frozenset(),
    ignored_procs: Set[str] = IGNORED_GUEST_PROCS,
    proc_root: Path = Path("/proc"),
) -> list[int]:
    """Returns PIDs whose `WAYLAND_DISPLAY` matches `wayland_display` exactly (`BUG-5`)."""
    holders: list[int] = []
    for info in iter_user_processes(uid=uid, exclude_pids=exclude_pids, proc_root=proc_root):
        if _matches_ignored(info, ignored_procs) or _is_waypipe_or_wayport_helper(info):
            continue
        if info.environ.get("WAYLAND_DISPLAY") == wayland_display:
            holders.append(info.pid)
    return sorted(holders)


def is_chromium_binary(
    cmd0: str,
    chromium_binaries: Sequence[str] = CHROMIUM_BINARIES,
) -> bool:
    """Matches only exact Chromium/Electron executables or their `-bin` wrappers (`BUG-6`)."""
    exe = Path(cmd0).name.lower()
    if not exe:
        return False
    for entry in chromium_binaries:
        lowered = entry.lower()
        if exe == lowered or exe == f"{lowered}-bin":
            return True
    return False


def _normalize_target_name(target_app_name: str) -> str:
    normalized = Path(target_app_name).name.lower()
    changed = True
    while changed:
        changed = False
        if normalized.endswith(".sh"):
            normalized = normalized[:-3]
            changed = True
        if normalized.endswith("-bin"):
            normalized = normalized[:-4]
            changed = True
    return normalized


def matches_app_singleton_target(info: ProcInfo, target_app_name: str) -> bool:
    """Matches a process against an app target without arbitrary prefix matching (`BUG-6`)."""
    target = _normalize_target_name(target_app_name)
    if not target:
        return False
    allowed = {target, f"{target}-bin", f"{target}-desktop"}
    exe = info.exe_name.lower()
    cmd0_name = Path(info.cmdline[0]).name.lower() if info.cmdline else ""
    comm = info.comm.lower()
    if exe and exe in allowed:
        return True
    if cmd0_name and cmd0_name in allowed:
        return True
    if comm and comm in allowed:
        return True
    # `/proc/<pid>/comm` is truncated to 15 chars; when exe/cmdline already matched
    # longer targets this returned above, and when exe is unreadable (e.g. restricted
    # permissions) comm is the only remaining clue.
    return len(target) > 15 and comm == target[:15] and not exe


def _has_live_wayland_socket(environ: Mapping[str, str], runtime_dir: Path) -> bool:
    proc_wd = environ.get("WAYLAND_DISPLAY", "").strip()
    if not proc_wd:
        return False
    proc_path = Path(proc_wd)
    proc_sock = proc_path if proc_path.is_absolute() else runtime_dir / proc_wd
    try:
        st = os.stat(proc_sock)
    except OSError:
        return False
    return stat.S_ISSOCK(st.st_mode)


def find_conflicting_singleton_pids(
    target_cmd0: str,
    *,
    current_wayland_display: str,
    runtime_dir: Path | None = None,
    uid: int | None = None,
    exclude_pids: Set[int] = frozenset(),
    ignored_procs: Set[str] = IGNORED_GUEST_PROCS,
    proc_root: Path = Path("/proc"),
) -> list[int]:
    """Finds conflicting local-desktop GUI instances for singleton takeover (`BUG-6`)."""
    resolved_runtime_dir = (
        runtime_dir
        if runtime_dir is not None
        else Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
    )
    matches: list[int] = []
    for info in iter_user_processes(uid=uid, exclude_pids=exclude_pids, proc_root=proc_root):
        if _matches_ignored(info, ignored_procs) or _is_waypipe_or_wayport_helper(info):
            continue
        if not matches_app_singleton_target(info, target_cmd0):
            continue
        has_display = bool(info.environ.get("WAYLAND_DISPLAY")) or bool(
            info.environ.get("DISPLAY")
        )
        if not has_display:
            continue
        if info.environ.get("WAYLAND_DISPLAY", "") == current_wayland_display:
            continue
        if info.environ.get("WAYPORT_SESSION") == "1" and _has_live_wayland_socket(
            info.environ, resolved_runtime_dir
        ):
            continue
        matches.append(info.pid)
    return sorted(matches)


def has_other_live_wayport_instance(
    target_cmd0: str,
    *,
    current_instance_id: str,
    runtime_dir: Path,
    uid: int | None = None,
    exclude_pids: Set[int] = frozenset(),
    ignored_procs: Set[str] = IGNORED_GUEST_PROCS,
    proc_root: Path = Path("/proc"),
) -> bool:
    for info in iter_user_processes(uid=uid, exclude_pids=exclude_pids, proc_root=proc_root):
        if _matches_ignored(info, ignored_procs) or _is_waypipe_or_wayport_helper(info):
            continue
        if info.environ.get("WAYPORT_SESSION") != "1":
            continue
        if (
            current_instance_id
            and info.environ.get("WAYPORT_INSTANCE_ID") == current_instance_id
        ):
            continue
        if not matches_app_singleton_target(info, target_cmd0):
            continue
        if _has_live_wayland_socket(info.environ, runtime_dir):
            return True
    return False


def _pid_alive(pid: int) -> bool:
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


def _wait_until_gone(
    pids: list[int],
    *,
    timeout: float,
    poll_interval: float,
) -> list[int]:
    deadline = time.monotonic() + max(0.0, timeout)
    remaining = [pid for pid in pids if _pid_alive(pid)]
    while remaining and time.monotonic() < deadline:
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
        remaining = [pid for pid in remaining if _pid_alive(pid)]
    return remaining


def takeover_conflicting_singletons(
    target_cmd0: str,
    *,
    current_wayland_display: str,
    runtime_dir: Path | None = None,
    uid: int | None = None,
    exclude_pids: Set[int] = frozenset(),
    ignored_procs: Set[str] = IGNORED_GUEST_PROCS,
    proc_root: Path = Path("/proc"),
    term_timeout: float = 1.5,
    kill_timeout: float = 0.5,
    poll_interval: float = 0.05,
) -> list[int]:
    """Gently terminates conflicting local singleton instances (`BUG-6`)."""
    pids = find_conflicting_singleton_pids(
        target_cmd0,
        current_wayland_display=current_wayland_display,
        runtime_dir=runtime_dir,
        uid=uid,
        exclude_pids=exclude_pids,
        ignored_procs=ignored_procs,
        proc_root=proc_root,
    )
    if not pids:
        return []
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    remaining = _wait_until_gone(pids, timeout=term_timeout, poll_interval=poll_interval)
    if remaining:
        for pid in remaining:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
        _wait_until_gone(remaining, timeout=kill_timeout, poll_interval=poll_interval)
    return pids
