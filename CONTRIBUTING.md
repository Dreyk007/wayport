# Contributing to `wayport`

Contributions, bug reports, and feature requests are welcome!

## Development Setup

`wayport v0.3.0` is a modular Python 3.10+ package under `src/wayport/`, compiled into a single self-contained Nuitka `--mode=onefile` ELF binary with **no host/guest system Python dependencies** (the runtime uses `msgspec`, `dbus-fast`, and `Pillow`, all bundled into the binary).

### Repository Layout

```text
src/wayport/
├── __init__.py          # __version__, get_build_id(), is_compiled_binary(), resolve_compiled_binary_path()
├── __main__.py          # run_entrypoint(): SIGPIPE=SIG_IGN, line-buffered streams, main() exit
├── cli.py               # argparse CLI + lazily imported subcommand dispatch
├── config.py            # XDG HostPaths, config.toml msgspec models, 5-level RuntimeConfig precedence
├── constants.py         # transport defaults, Wayland wire masks, exception hierarchy
├── protocol.py          # msgspec Control + Tray JSON-RPC schemas and JSONL framing
├── desktop.py           # XDG-shadowing .desktop discovery, Exec rewriting, --mimetypes, icon validation
├── ssh.py               # OpenSSH ControlMaster command builder, remote quoting, guest wrapper renderer
├── stream_bridge.py     # accept_verified_vsock (SEC-1), boundary-safe streaming masks (PERF-3)
├── transport/
│   ├── base.py          # TransportBackend / StreamingSession ABCs, create_control_transport
│   ├── ssh_transport.py # SSHControlTransport, ControlMaster multiplexing, atomic self-deploy
│   └── vsock_transport.py # VsockControlTransport (AF_VSOCK JSON-RPC)
├── host/
│   ├── exporter.py      # list, export_bundle, remove, install-guest (local/remote)
│   ├── runner.py        # run_guest_application (hybrid/vsock/ssh), bridge + SSH forwarding
│   ├── systemd.py       # host tray + guest daemon systemd user units
│   ├── doctor.py        # host & guest diagnostics (hybrid/vsock/ssh)
│   └── tray_daemon.py   # asyncio + dbus-fast + Pillow host tray/notification bridge
└── guest/
    ├── daemon.py        # wayport guest daemon (AF_VSOCK :5000, --oneshot, --stdio)
    ├── wrapper.py       # Python guest wrapper (portals, singleton takeover, subreaper wait loop)
    ├── portals.py       # PortalSessionLease, xdg-desktop-portal routing + backup/restore
    ├── proc.py          # zero-fork /proc inspection, PR_SET_CHILD_SUBREAPER, singleton takeover
    └── tray_agent.py    # asyncio + dbus-fast guest SNI watcher / Notifications / ScreenSaver
```

Root-level files:

* `wayport` — repository-checkout Python 3 launcher (inserts `src/` on `sys.path`, delegates to `wayport.__main__:run_entrypoint`).
* `install.sh` — installer/uninstaller (prebuilt ELF binary, `--binary <PATH>`, `--guest`, source-checkout fallback, full XDG/portal cleanup).
* `scripts/build_binary.py` — Nuitka `--mode=onefile --deployment` builder with staged `_EMBEDDED_BUILD_ID` injection and post-build smoke tests.

### Local Environment

```bash
git clone https://github.com/Dreyk007/wayport.git
cd wayport
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

The `dev` extra installs `pytest`, `pytest-asyncio`, `ruff`, `mypy`, `nuitka`, and `patchelf` (Linux; required by Nuitka). For shell checks also install `shellcheck` (`sudo apt install -y shellcheck`).

## Running Automated Checks

Before opening a pull request, verify that all checks pass:

```bash
# 1. Lint
.venv/bin/ruff check src/ tests/ scripts/

# 2. Type check
.venv/bin/mypy src/wayport scripts/build_binary.py

# 3. Unit, integration, and end-to-end tests
.venv/bin/pytest -v tests/

# 4. Shell checks
shellcheck install.sh
.venv/bin/python3 -c "from wayport.ssh import render_guest_wayport_wrapper; print(render_guest_wayport_wrapper())" | shellcheck -s sh -

# 5. Repo launcher smoke test
./wayport --version
```

## Building the Single-File Binary

`scripts/build_binary.py` stages `src/wayport` into `build/nuitka/staged_src/wayport`, injects the deterministic 12-hex source digest as `_EMBEDDED_BUILD_ID` in the **staged** `__init__.py` (never mutating `src/`), compiles via Nuitka `--mode=onefile --deployment` (required so `-c`/`-m` CLI flags are not rejected by Nuitka's dev-only self-execution guard), atomically installs the ELF to `--output`, and runs smoke tests:

```bash
.venv/bin/python3 scripts/build_binary.py
# -> dist/wayport (ELF, mode 0755) + smoke tests (--version, config show --json, -m ssh -c zstd, guest wrapper --inner, guest daemon --oneshot ping)

# Or install the built binary atomically into ~/.local/bin:
./install.sh
```

Confirm `src/wayport/__init__.py` still contains `_EMBEDDED_BUILD_ID: str | None = None` after building; if it does not, the staging isolation was bypassed.

## Guidelines

* Keep user-configurable defaults in `src/wayport/constants.py` and the documented template in `config.py:render_default_config_toml()`.
* Preserve compatibility across all three transport modes (`hybrid`, `vsock`/`socket`, and `ssh`).
* Never interpolate untrusted strings (desktop entry fields, icon names, filenames) into shell or inline Python code — pass them via `sys.argv`, `shlex.quote`, or JSON-RPC.
* Keep the compiled-binary contract intact: use `resolve_compiled_binary_path()` (outer ELF) instead of `sys.executable` when self-deploying or spawning nested `wayport` helpers.
* Add or update focused tests under `tests/` (`test_config.py`, `test_protocol.py`, `test_cli.py`, `test_stage*_*.py`, `test_wayport.py`) for any bug fix or new feature.
* Update `README.md` and `ARCHITECTURE.md` when changing user-facing behavior, CLI flags, config keys, or wire protocols.
* All code, scripts, tests, workflows, and documentation must be written in English.

## License

By contributing, you agree that your contributions will be licensed under the **GNU General Public License v3.0 or later** (`GPL-3.0-or-later`).
