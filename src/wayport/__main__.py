# SPDX-License-Identifier: GPL-3.0-or-later
"""Process entrypoint for the wayport console script."""

from __future__ import annotations

import os
import signal
import sys
from typing import NoReturn

from wayport.cli import main


def run_entrypoint() -> NoReturn:
    """Configures process signal/stream behavior, runs main(), and exits with its code."""
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)
    rc = main()
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except (OSError, ValueError):
            pass
    sys.exit(rc)


if __name__ == "__main__":
    run_entrypoint()
