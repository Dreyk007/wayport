# SPDX-License-Identifier: GPL-3.0-or-later
"""Pure-VSOCK control transport speaking `wayport.protocol` JSON-RPC to the guest daemon."""

from __future__ import annotations

import base64
import contextlib
import socket
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TypeVar

from wayport import get_build_id
from wayport.config import HostPaths, RuntimeConfig
from wayport.constants import ProtocolError, TransportError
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
    StartTrayRequest,
    TerminateRequest,
    decode_stream_frame,
    encode_jsonl,
)
from wayport.transport.base import (
    StreamingSession,
    TransportBackend,
    decode_response,
)

T = TypeVar("T")


class VsockStreamingSession(StreamingSession):
    """Streaming control session multiplexed over one AF_VSOCK connection."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock
        self._reader = sock.makefile("rb")
        self._pid = 0
        self._closed = False

    @property
    def pid(self) -> int:
        return self._pid

    def iter_events(self) -> Iterator[ControlStreamEvent | ErrorResponse]:
        while True:
            try:
                raw = self._reader.readline()
            except OSError as exc:
                if self._closed:
                    break
                raise TransportError(f"VSOCK session read failed: {exc}") from exc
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
        if self._closed:
            return
        with contextlib.suppress(OSError):
            self._sock.sendall(encode_jsonl(TerminateRequest()))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError):
            self._reader.close()
        with contextlib.suppress(OSError):
            self._sock.close()


class VsockControlTransport(TransportBackend):
    """Control plane over pure AF_VSOCK JSON-RPC to `wayport guest daemon`."""

    def __init__(
        self,
        cfg: RuntimeConfig,
        *,
        paths: HostPaths | None = None,
        connect_fn: Callable[[], socket.socket] | None = None,
    ) -> None:
        self.cfg = cfg
        self.paths = paths
        self._connect_fn = connect_fn
        self._ping_cache: PingResponse | None = None

    def _open_socket(self, *, timeout: float | None = 10.0) -> socket.socket:
        if self._connect_fn is not None:
            try:
                sock = self._connect_fn()
            except OSError as exc:
                raise TransportError(
                    f"Cannot connect to guest VSOCK control endpoint: {exc}"
                ) from exc
            if timeout is not None:
                with contextlib.suppress(OSError):
                    sock.settimeout(timeout)
            return sock
        if self.cfg.vsock_cid is None:
            raise TransportError("Guest VSOCK CID is not configured.")
        try:
            sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
            if timeout is not None:
                sock.settimeout(timeout)
            sock.connect((self.cfg.vsock_cid, self.cfg.vsock_control_port))
            return sock
        except OSError as exc:
            raise TransportError(
                f"Cannot connect to guest AF_VSOCK CID {self.cfg.vsock_cid} "
                f"port {self.cfg.vsock_control_port}: {exc}. "
                "Ensure the VM is running, Virtio VSOCK is attached, "
                "`wayport-guest.service` is active inside the VM "
                "(run `wayport install-guest`), and systemd lingering is enabled "
                '(`sudo loginctl enable-linger "$USER"`) if no user is logged into the VM.'
            ) from exc

    def _rpc(self, req: ControlRequest, resp_type: type[T], *, timeout: float = 15.0) -> T:
        sock = self._open_socket(timeout=timeout)
        raw = b""
        try:
            sock.sendall(encode_jsonl(req))
            reader = sock.makefile("rb")
            try:
                raw = reader.readline()
            finally:
                reader.close()
        except OSError as exc:
            raise TransportError(f"VSOCK RPC I/O error: {exc}") from exc
        finally:
            with contextlib.suppress(OSError):
                sock.close()
        return decode_response(raw, resp_type)

    def ping(self, *, ensure_deployed: bool = True) -> PingResponse:
        return self._rpc(PingRequest(), PingResponse)

    def ensure_guest_ready(self) -> PingResponse:
        if self._ping_cache is not None:
            return self._ping_cache
        info = self.ping()
        if not info.ok:
            raise TransportError("Guest VSOCK control daemon reported an error during ping.")
        host_build = get_build_id()
        if info.build_id != host_build:
            print(
                f"[WARN] Guest wayport build mismatch for '{self.cfg.vm_label}': "
                f"guest={info.build_id or 'unknown'} (version {info.version or 'unknown'}) "
                f"host={host_build}. Re-run `wayport install-guest` inside the guest to update it.",
                file=sys.stderr,
            )
        self._ping_cache = info
        return info

    def resolve_expected_vsock_cid(self) -> int:
        if self.cfg.vsock_cid is None:
            raise TransportError(
                "VSOCK mode requires an explicit guest CID; pass --cid <N> or --target vsock://<N>."
            )
        return self.cfg.vsock_cid

    def remote_wayport_command(self) -> list[str]:
        return [str(Path(self.cfg.guest_bin_dir).expanduser() / "wayport")]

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

    def start_app_session(self, req: RunAppRequest) -> StreamingSession:
        sock = self._open_socket(timeout=None)
        try:
            sock.sendall(encode_jsonl(req))
        except OSError as exc:
            with contextlib.suppress(OSError):
                sock.close()
            raise TransportError(f"Failed to start VSOCK session: {exc}") from exc
        return VsockStreamingSession(sock)

    def start_tray_session(
        self,
        *,
        vsock_port: int | None,
        stdio: bool = False,
        debug: bool = False,
    ) -> StreamingSession:
        if vsock_port is None or not (1 <= vsock_port <= 65535):
            raise TransportError(
                f"start_tray_session requires a valid vsock_port in 1..65535, got {vsock_port!r}."
            )
        sock = self._open_socket(timeout=None)
        try:
            sock.sendall(encode_jsonl(StartTrayRequest(vsock_port=vsock_port, debug=debug)))
        except OSError as exc:
            with contextlib.suppress(OSError):
                sock.close()
            raise TransportError(f"Failed to start VSOCK tray session: {exc}") from exc
        return VsockStreamingSession(sock)

    def install_guest_service(self, *, local: bool = False) -> None:
        if local:
            from wayport.host.exporter import install_local_guest_components

            install_local_guest_components(self.cfg, paths=self.paths)
            return
        raise TransportError(
            "Installing the guest service over pure VSOCK is not possible; "
            "run `wayport install-guest --local` inside the guest or use SSH mode."
        )

    def check_health(self) -> tuple[bool, str]:
        try:
            info = self.ping()
            return True, f"VSOCK guest daemon reachable (version {info.version}, uid {info.uid})"
        except TransportError as exc:
            return False, str(exc)
