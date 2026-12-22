# SPDX-License-Identifier: GPL-3.0-or-later
"""Abstract control-plane transport contracts and response decoding helpers."""

from __future__ import annotations

import subprocess
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from types import TracebackType
from typing import TypeVar

import msgspec

from wayport.config import HostPaths, RuntimeConfig
from wayport.constants import ProtocolError, TransportError
from wayport.protocol import (
    AppEntry,
    ControlStreamEvent,
    ErrorResponse,
    ExportBundleResponse,
    PingResponse,
    RunAppRequest,
    decode_jsonl,
)

T = TypeVar("T")


def decode_response(raw: bytes | str, resp_type: type[T]) -> T:
    """Decodes a control response, raising `TransportError` for errors or malformed payloads."""
    payload = raw.strip() if isinstance(raw, bytes) else raw.strip().encode("utf-8")
    if not payload:
        raise TransportError("Empty response from guest control daemon.")
    try:
        obj = msgspec.json.decode(payload)
    except (msgspec.DecodeError, msgspec.ValidationError) as exc:
        raise TransportError(f"Invalid JSON from guest control daemon: {exc}") from exc
    if isinstance(obj, dict) and obj.get("ok") is False:
        try:
            err = decode_jsonl(payload, ErrorResponse)
        except ProtocolError:
            err = ErrorResponse(ok=False, error="Unknown guest control error")
        raise TransportError(err.error or "Guest control request failed")
    try:
        return decode_jsonl(payload, resp_type)
    except ProtocolError as exc:
        raise TransportError(f"Invalid response from guest control daemon: {exc}") from exc


class StreamingSession(ABC):
    """A live guest streaming RPC session (`run` or `start_tray`)."""

    @property
    @abstractmethod
    def pid(self) -> int:
        """Remote guest process id reported by the `started` event (0 if unknown)."""

    @abstractmethod
    def iter_events(self) -> Iterator[ControlStreamEvent | ErrorResponse]:
        """Yields decoded control stream events until exit/EOF."""

    @abstractmethod
    def terminate(self) -> None:
        """Requests graceful termination of the guest process group."""

    @abstractmethod
    def close(self) -> None:
        """Releases all local resources associated with the session."""

    def __enter__(self) -> StreamingSession:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


class TransportBackend(ABC):
    """Abstract host-to-guest control plane."""

    @abstractmethod
    def ping(self, *, ensure_deployed: bool = True) -> PingResponse:
        ...

    @abstractmethod
    def ensure_guest_ready(self) -> PingResponse:
        ...

    @abstractmethod
    def resolve_expected_vsock_cid(self) -> int:
        ...

    @abstractmethod
    def remote_wayport_command(self) -> list[str]:
        ...

    @abstractmethod
    def list_apps(self) -> list[AppEntry]:
        ...

    @abstractmethod
    def get_desktop(self, app_id: str) -> str:
        ...

    @abstractmethod
    def get_icon(self, icon_name: str) -> tuple[str, bytes] | None:
        ...

    @abstractmethod
    def export_bundle(self, app_ids: Sequence[str]) -> ExportBundleResponse:
        ...

    @abstractmethod
    def start_app_session(self, req: RunAppRequest) -> StreamingSession:
        ...

    @abstractmethod
    def start_tray_session(
        self,
        *,
        vsock_port: int | None,
        stdio: bool = False,
        debug: bool = False,
    ) -> StreamingSession | subprocess.Popen[bytes]:
        ...

    @abstractmethod
    def install_guest_service(self, *, local: bool = False) -> None:
        ...

    @abstractmethod
    def check_health(self) -> tuple[bool, str]:
        ...


def create_control_transport(
    cfg: RuntimeConfig,
    *,
    paths: HostPaths | None = None,
) -> TransportBackend:
    """Returns the transport matching `cfg.mode` (`vsock` or SSH-based)."""
    if cfg.mode == "vsock":
        from wayport.transport.vsock_transport import VsockControlTransport

        return VsockControlTransport(cfg, paths=paths)
    from wayport.transport.ssh_transport import SSHControlTransport

    return SSHControlTransport(cfg, paths=paths)


__all__ = [
    "StreamingSession",
    "TransportBackend",
    "create_control_transport",
    "decode_response",
]
