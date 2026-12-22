# SPDX-License-Identifier: GPL-3.0-or-later
"""wayport: Seamless remote and KVM guest application bridge for Wayland."""

from __future__ import annotations

import hashlib
import shutil
import sys
from pathlib import Path

__version__ = "0.3.0"

_EMBEDDED_BUILD_ID: str | None = None
_CACHED_BUILD_ID: str | None = None


def is_compiled_binary() -> bool:
    """Returns True when running inside a compiled Nuitka or frozen binary."""
    return "__compiled__" in globals() or bool(getattr(sys, "frozen", False))


def resolve_compiled_binary_path() -> Path | None:
    """Returns the outer self-contained ELF binary path when compiled, else None."""
    if not is_compiled_binary():
        return None
    if sys.argv and sys.argv[0]:
        argv0 = sys.argv[0]
        candidate = Path(argv0)
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            pass
        if "/" not in argv0:
            resolved = shutil.which(argv0)
            if resolved:
                try:
                    which_candidate = Path(resolved)
                    if which_candidate.is_file():
                        return which_candidate.resolve()
                except OSError:
                    pass
    exe = Path(sys.executable)
    try:
        if exe.is_file():
            return exe.resolve()
    except OSError:
        pass
    return None


def _compute_build_id() -> str:
    package_root = Path(__file__).resolve().parent
    sources = sorted(package_root.rglob("*.py"), key=lambda p: p.relative_to(package_root).as_posix())
    if sources and "__compiled__" not in globals():
        digest = hashlib.sha256()
        for source in sources:
            rel_path = source.relative_to(package_root).as_posix()
            digest.update(rel_path.encode("utf-8"))
            digest.update(b"\x00")
            digest.update(source.read_bytes())
            digest.update(b"\x00")
        return digest.hexdigest()[:12]
    digest = hashlib.sha256()
    binary_path = resolve_compiled_binary_path() or Path(sys.executable).resolve()
    try:
        with binary_path.open("rb") as binary:
            while chunk := binary.read(65536):
                digest.update(chunk)
    except OSError:
        digest.update(__version__.encode("utf-8"))
    return digest.hexdigest()[:12]


def get_build_id() -> str:
    """Returns the embedded release build id or a deterministic source digest."""
    global _CACHED_BUILD_ID
    if _EMBEDDED_BUILD_ID:
        return _EMBEDDED_BUILD_ID
    if _CACHED_BUILD_ID is None:
        _CACHED_BUILD_ID = _compute_build_id()
    return _CACHED_BUILD_ID
