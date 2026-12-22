# SPDX-License-Identifier: GPL-3.0-or-later
"""SSH control transport with managed ControlMaster, atomic self-deploy, and RPC."""

from __future__ import annotations

import base64
import contextlib
import json
import platform
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import IO, Any, TypeVar

from wayport import get_build_id, resolve_compiled_binary_path
from wayport.config import HostPaths, RuntimeConfig, resolve_host_paths
from wayport.constants import (
    GUEST_SYSTEMD_UNIT_NAME,
    ProtocolError,
    TransportError,
)
from wayport.protocol import (
    AppEntry,
    ControlRequest,
    ControlStreamEvent,
    DesktopResponse,
    ErrorEvent,
    ErrorResponse,
    ExitEvent,
    ExportBundleRequest,
    ExportBundleResponse,
    GetDesktopRequest,
    GetIconRequest,
    IconResponse,
    ListAppsRequest,
    ListAppsResponse,
    PingRequest,
    PingResponse,
    RunAppRequest,
    StartedEvent,
    TerminateRequest,
    decode_stream_frame,
    encode_jsonl,
)
from wayport.ssh import (
    build_source_bundle,
    build_ssh_base_cmd,
    quote_remote_guest_path,
    remote_guest_dir_expr,
    render_guest_wayport_wrapper,
)
from wayport.transport.base import (
    StreamingSession,
    TransportBackend,
    decode_response,
)

T = TypeVar("T")

_RunFn = Callable[..., subprocess.CompletedProcess[bytes]]
_PopenFn = Callable[..., subprocess.Popen[bytes]]


class SSHStreamingSession(StreamingSession):
    """Streams control events from a `guest daemon --oneshot` SSH subprocess."""

    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self._proc = proc
        self._pid = 0
        self._closed = False
        self._stdin: IO[bytes] | None = proc.stdin
        self._stdout: IO[bytes] | None = proc.stdout
        self._stderr: IO[bytes] | None = proc.stderr

    @property
    def pid(self) -> int:
        return self._pid

    def iter_events(self) -> Iterator[ControlStreamEvent | ErrorResponse]:
        stream = self._stdout
        if stream is None:
            return
        while True:
            try:
                raw = stream.readline()
            except (OSError, ValueError):
                break
            if not raw:
                break
            if not raw.strip():
                continue
            try:
                frame = decode_stream_frame(raw)
            except ProtocolError:
                continue
            if isinstance(frame, StartedEvent):
                self._pid = frame.pid
            yield frame
            if isinstance(frame, ExitEvent | ErrorEvent | ErrorResponse):
                break

    def terminate(self) -> None:
        if self._closed or self._stdin is None:
            return
        with contextlib.suppress(OSError, ValueError):
            self._stdin.write(encode_jsonl(TerminateRequest()))
            self._stdin.flush()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._stdin is not None:
            with contextlib.suppress(OSError):
                self._stdin.close()
        if self._proc.poll() is None:
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    self._proc.terminate()
                try:
                    self._proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(OSError):
                        self._proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        self._proc.wait(timeout=1.0)
        for stream in (self._stdout, self._stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        self._stdin = None
        self._stdout = None
        self._stderr = None


class SSHControlTransport(TransportBackend):
    """Control plane implemented over non-interactive OpenSSH (`BatchMode=yes`)."""

    def __init__(
        self,
        cfg: RuntimeConfig,
        *,
        paths: HostPaths | None = None,
        run_fn: _RunFn | None = None,
        popen_fn: _PopenFn | None = None,
    ) -> None:
        self.cfg = cfg
        self.paths = paths if paths is not None else resolve_host_paths()
        self._run_fn = run_fn
        self._popen_fn = popen_fn
        self._ping_cache: PingResponse | None = None

    # ------------------------------------------------------------------
    # Low-level process helpers
    # ------------------------------------------------------------------

    def _run_process(
        self,
        cmd: Sequence[str],
        *,
        stdin_bytes: bytes | None = None,
        check: bool = True,
        what: str = "SSH command",
    ) -> subprocess.CompletedProcess[bytes]:
        try:
            if self._run_fn is not None:
                res = self._run_fn(
                    list(cmd),
                    input=stdin_bytes,
                    capture_output=True,
                )
            else:
                res = subprocess.run(
                    list(cmd),
                    input=stdin_bytes,
                    capture_output=True,
                )
        except FileNotFoundError as exc:
            raise TransportError("OpenSSH client (`ssh`) is not installed on the host.") from exc
        except OSError as exc:
            raise TransportError(f"Failed to execute ssh: {exc}") from exc
        if check and res.returncode != 0:
            stderr_raw = res.stderr
            if isinstance(stderr_raw, bytes | bytearray):
                err_text = bytes(stderr_raw).decode("utf-8", errors="replace").strip()
            else:
                err_text = str(stderr_raw or "").strip()
            raise TransportError(
                f"{what} failed on '{self.cfg.vm_target}': {err_text or f'exit {res.returncode}'}"
            )
        return res

    def _run_ssh(
        self,
        remote_cmd: str,
        *,
        stdin_bytes: bytes | None = None,
        check: bool = True,
        use_control_master: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        cmd = [
            *build_ssh_base_cmd(
                self.cfg,
                paths=self.paths,
                use_control_master=use_control_master,
            ),
            remote_cmd,
        ]
        return self._run_process(cmd, stdin_bytes=stdin_bytes, check=check)

    def _remote_wayport_path(self) -> str:
        return quote_remote_guest_path(self.cfg.guest_bin_dir, "wayport")

    def _remote_daemon_cmd(self, *extra: str) -> str:
        return " ".join([self._remote_wayport_path(), "guest", "daemon", *extra])

    # ------------------------------------------------------------------
    # Deployment cache & atomic self-deploy (BUG-2, BUG-3)
    # ------------------------------------------------------------------

    def _deploy_marker_path(self) -> Path:
        return self.paths.cache_dir / f"deployed-{self.cfg.target_cache_key}.json"

    def _write_deploy_marker(self, build_id: str) -> None:
        marker = self._deploy_marker_path()
        with contextlib.suppress(OSError):
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                json.dumps({"build_id": build_id, "deployed_at": int(time.time())}),
                encoding="utf-8",
            )

    def _deploy_guest_binary(self) -> None:
        if resolve_compiled_binary_path() is not None:
            self._deploy_compiled_binary()
        else:
            self._deploy_source_bundle()

    def _deploy_compiled_binary(self) -> None:
        compiled_bin = resolve_compiled_binary_path()
        if compiled_bin is None:
            raise TransportError("No compiled wayport binary is available for deployment.")
        res = self._run_ssh("uname -m", check=True, use_control_master=True)
        remote_arch = res.stdout.decode("utf-8", errors="replace").strip()
        host_arch = platform.machine()
        if remote_arch and remote_arch != host_arch:
            raise TransportError(
                f"Guest architecture '{remote_arch}' does not match host binary architecture "
                f"'{host_arch}'. Install a matching {remote_arch} wayport binary in "
                f"'{self.cfg.guest_bin_dir}/wayport' inside the guest."
            )
        try:
            payload = compiled_bin.read_bytes()
        except OSError as exc:
            raise TransportError(f"Cannot read compiled wayport binary: {exc}") from exc
        dir_expr = remote_guest_dir_expr(self.cfg.guest_bin_dir)
        tmp_bin = f"{dir_expr}/.wayport.tmp.$$"
        final_bin = f"{dir_expr}/wayport"
        remote_cmd = (
            f"mkdir -p {dir_expr} && cat > {tmp_bin} && chmod 0755 {tmp_bin} "
            f"&& mv -f {tmp_bin} {final_bin}"
        )
        self._run_ssh(remote_cmd, stdin_bytes=payload, check=True, use_control_master=True)

    def _deploy_source_bundle(self) -> None:
        bundle = build_source_bundle()
        dir_expr = remote_guest_dir_expr(self.cfg.guest_bin_dir)
        tmp_src = f"{dir_expr}/.wayport-src.tmp.$$"
        final_src = f"{dir_expr}/.wayport-src"
        backup_src = f"{dir_expr}/.wayport-src.old.$$"
        tmp_bin = f"{dir_expr}/.wayport.tmp.$$"
        final_bin = f"{dir_expr}/wayport"
        wrapper = render_guest_wayport_wrapper(self.cfg.guest_bin_dir)
        remote_cmd = (
            f"set -e; mkdir -p {dir_expr}; "
            f"rm -rf {tmp_src}; mkdir -p {tmp_src}; "
            f"tar -xzf - -C {tmp_src}; "
            f"if [ -e {final_src} ]; then mv {final_src} {backup_src}; fi; "
            f"mv {tmp_src} {final_src}; "
            f"if [ -e {backup_src} ]; then rm -rf {backup_src}; fi; "
            f"printf '%s' {shlex.quote(wrapper)} > {tmp_bin}; "
            f"chmod 0755 {tmp_bin}; "
            f"mv -f {tmp_bin} {final_bin}"
        )
        self._run_ssh(remote_cmd, stdin_bytes=bundle, check=True, use_control_master=True)

    # ------------------------------------------------------------------
    # Control plane RPC
    # ------------------------------------------------------------------

    def _ping_once(self) -> PingResponse:
        res = self._run_ssh(
            self._remote_daemon_cmd("--oneshot"),
            stdin_bytes=encode_jsonl(PingRequest()),
            check=False,
            use_control_master=True,
        )
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip() if res.stderr else ""
            raise TransportError(
                f"Guest wayport binary is not reachable on '{self.cfg.vm_target}': "
                f"{err or f'exit {res.returncode}'}"
            )
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        if not lines:
            raise TransportError("Empty response from guest wayport daemon.")
        return decode_response(lines[0], PingResponse)

    def ping(self, *, ensure_deployed: bool = True) -> PingResponse:
        if ensure_deployed:
            return self.ensure_guest_ready()
        return self._ping_once()

    def ensure_guest_ready(self) -> PingResponse:
        expected_build = get_build_id()
        if (
            self._ping_cache is not None
            and self._ping_cache.ok
            and self._ping_cache.build_id == expected_build
        ):
            return self._ping_cache
        ping: PingResponse | None = None
        try:
            ping = self._ping_once()
        except TransportError:
            ping = None
        if ping is not None and ping.ok and ping.build_id == expected_build:
            self._write_deploy_marker(expected_build)
            self._ping_cache = ping
            return ping
        # Remote binary missing, stale, or VM snapshot reverted -> atomic self-deploy.
        self._deploy_guest_binary()
        ping = self._ping_once()
        if not ping.ok:
            raise TransportError(
                "Guest wayport daemon did not respond correctly after deployment."
            )
        self._write_deploy_marker(expected_build)
        self._ping_cache = ping
        return ping

    def _rpc(self, req: ControlRequest, resp_type: type[T]) -> T:
        self.ensure_guest_ready()
        res = self._run_ssh(
            self._remote_daemon_cmd("--oneshot"),
            stdin_bytes=encode_jsonl(req),
            check=False,
            use_control_master=True,
        )
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip() if res.stderr else ""
            raise TransportError(
                f"SSH control request failed on '{self.cfg.vm_target}': "
                f"{err or f'exit {res.returncode}'}"
            )
        lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
        if not lines:
            raise TransportError("Empty response from guest wayport daemon.")
        return decode_response(lines[0], resp_type)

    def resolve_expected_vsock_cid(self) -> int:
        if self.cfg.vsock_cid is not None:
            return self.cfg.vsock_cid
        ping = self.ensure_guest_ready()
        if ping.vsock_cid is not None and ping.vsock_cid >= 3:
            return ping.vsock_cid
        raise TransportError(
            "Could not determine guest AF_VSOCK CID from /dev/vsock; "
            "pass --cid <N> explicitly or use --mode ssh."
        )

    def remote_wayport_command(self) -> list[str]:
        return [self._remote_wayport_path()]

    def list_apps(self) -> list[AppEntry]:
        resp = self._rpc(ListAppsRequest(), ListAppsResponse)
        return list(resp.apps)

    def get_desktop(self, app_id: str) -> str:
        resp = self._rpc(GetDesktopRequest(app_id=app_id), DesktopResponse)
        return resp.content

    def get_icon(self, icon_name: str) -> tuple[str, bytes] | None:
        if not icon_name:
            return None
        try:
            resp = self._rpc(GetIconRequest(icon_name=icon_name), IconResponse)
        except TransportError:
            return None
        try:
            return resp.ext, base64.b64decode(resp.b64)
        except ValueError:
            return None

    def export_bundle(self, app_ids: Sequence[str]) -> ExportBundleResponse:
        return self._rpc(ExportBundleRequest(app_ids=list(app_ids)), ExportBundleResponse)

    # ------------------------------------------------------------------
    # Streaming sessions
    # ------------------------------------------------------------------

    def _spawn(self, cmd: Sequence[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        try:
            if self._popen_fn is not None:
                proc = self._popen_fn(list(cmd), **kwargs)
            else:
                proc = subprocess.Popen(list(cmd), **kwargs)
        except FileNotFoundError as exc:
            raise TransportError("OpenSSH client (`ssh`) is not installed on the host.") from exc
        except OSError as exc:
            raise TransportError(f"Failed to start SSH session: {exc}") from exc
        return proc

    def start_app_session(self, req: RunAppRequest) -> StreamingSession:
        self.ensure_guest_ready()
        cmd = [
            *build_ssh_base_cmd(
                self.cfg,
                paths=self.paths,
                use_control_master=False,
            ),
            self._remote_daemon_cmd("--oneshot"),
        ]
        proc = self._spawn(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdin is not None
        try:
            proc.stdin.write(encode_jsonl(req))
            proc.stdin.flush()
        except OSError as exc:
            with contextlib.suppress(OSError):
                proc.kill()
            raise TransportError(f"Failed to send RunAppRequest over SSH: {exc}") from exc
        return SSHStreamingSession(proc)

    def start_tray_session(
        self,
        *,
        vsock_port: int | None,
        stdio: bool = False,
        debug: bool = False,
    ) -> subprocess.Popen[bytes]:
        if not stdio and (vsock_port is None or not (1 <= vsock_port <= 65535)):
            raise TransportError(
                "start_tray_session requires stdio=True or a valid vsock_port in 1..65535, "
                f"got {vsock_port!r}."
            )
        self.ensure_guest_ready()
        if stdio:
            remote_cmd = f"{self._remote_wayport_path()} guest tray-agent --stdio"
            if debug:
                remote_cmd = f"{remote_cmd} --debug"
            stdout_target: int = subprocess.PIPE
        else:
            remote_cmd = f"{self._remote_wayport_path()} guest tray-agent --vsock {vsock_port}"
            if debug:
                remote_cmd = f"{remote_cmd} --debug"
            stdout_target = subprocess.DEVNULL
        cmd = [
            *build_ssh_base_cmd(
                self.cfg,
                paths=self.paths,
                use_control_master=False,
            ),
            remote_cmd,
        ]
        return self._spawn(
            cmd,
            stdin=subprocess.PIPE,
            stdout=stdout_target,
            stderr=subprocess.PIPE,
        )

    # ------------------------------------------------------------------
    # Service installation & health
    # ------------------------------------------------------------------

    def install_guest_service(self, *, local: bool = False) -> None:
        if local:
            from wayport.host.exporter import install_local_guest_components

            install_local_guest_components(self.cfg, paths=self.paths)
            return
        if not self.cfg.vm_target:
            raise TransportError(
                "Remote `install-guest` requires --target user@host, "
                "or run `wayport install-guest --local` inside the VM."
            )
        self._deploy_guest_binary()
        self._ping_cache = None
        from wayport.host.systemd import render_guest_daemon_service_unit

        unit_text = render_guest_daemon_service_unit(self.cfg)
        remote_cmd = (
            'unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"; '
            'mkdir -p "$unit_dir" && '
            f'cat > "$unit_dir/.{GUEST_SYSTEMD_UNIT_NAME}.tmp.$$" && '
            f'chmod 0644 "$unit_dir/.{GUEST_SYSTEMD_UNIT_NAME}.tmp.$$" && '
            f'mv -f "$unit_dir/.{GUEST_SYSTEMD_UNIT_NAME}.tmp.$$" '
            f'"$unit_dir/{GUEST_SYSTEMD_UNIT_NAME}" && '
            "systemctl --user daemon-reload && "
            f"systemctl --user enable --now {GUEST_SYSTEMD_UNIT_NAME} && "
            f"systemctl --user restart {GUEST_SYSTEMD_UNIT_NAME}"
        )
        self._run_ssh(
            remote_cmd,
            stdin_bytes=unit_text.encode("utf-8"),
            check=True,
            use_control_master=True,
        )
        linger = self._run_ssh(
            'if command -v loginctl >/dev/null 2>&1; then '
            'loginctl enable-linger "$USER" >/dev/null 2>&1 || true; '
            'loginctl show-user "$USER" -p Linger 2>/dev/null || true; '
            "fi",
            check=False,
            use_control_master=True,
        )
        if b"Linger=yes" not in linger.stdout:
            print(
                "[WARN] Could not verify systemd linger on guest. "
                'Run `sudo loginctl enable-linger "$USER"` inside the VM so the daemon '
                "starts on boot without login.",
                file=sys.stderr,
            )

    def check_health(self) -> tuple[bool, str]:
        try:
            res = self._run_ssh(
                "command -v waypipe && uname -m",
                check=True,
                use_control_master=True,
            )
            out = res.stdout.decode("utf-8", errors="replace").strip()
            lines = [line.strip() for line in out.splitlines() if line.strip()]
            return True, f"SSH reachable ({', '.join(lines)})"
        except TransportError as exc:
            return False, str(exc)
