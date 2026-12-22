# `wayport` Architecture

This document describes the internal architecture, transport modes, wire protocols, process lifecycle, and security model of `wayport` (`v0.3.0`).

---

## 1. Design Philosophy & Motivation

Running GUI applications from a Linux KVM guest or remote Linux host seamlessly on a modern **KDE Plasma 6 (Wayland)** desktop requires solving five distinct problems that break traditional VM display protocols (SPICE, RDP, Xpra) and raw `waypipe ssh`:

1. **Per-monitor fractional scaling:** Each guest window must be presented to the host compositor (KWin) as an independent `wl_surface` so `wp_fractional_scale_v1` scales crisply across mixed-DPI displays (e.g., 1080p @ 100% + 4K @ 150%).
2. **Cross-version `waypipe` interoperability & transport flexibility:** Hosts (e.g. Ubuntu LTS with C `waypipe 0.8.x`) and guests (e.g. Debian Testing/Arch with Rust `waypipe 0.10+/0.11+`) must interoperate reliably over either `AF_VSOCK` or SSH Unix-socket forwarding.
3. **Desktop integration beyond window pixels:** Chromium/Electron and KDE apps rely on D-Bus services (`StatusNotifierItem`, `com.canonical.dbusmenu`, `org.freedesktop.Notifications`, `org.freedesktop.ScreenSaver`, `org.freedesktop.portal.FileChooser`) that otherwise trap dialogs inside the guest or freeze the UI for 60–120s in headless VMs.
4. **Host power-management safety:** Background Electron/Chromium apps routinely request Wayland idle inhibition (`zwp_idle_inhibit_manager_v1`) and D-Bus `ScreenSaver.Inhibit`, preventing laptops from blanking or suspending.
5. **Deterministic teardown:** Helper subprocesses (`chrome_crashpad_handler`, `zygote`, renderers) must not keep sessions hanging after the user closes the window or clicks "Quit" in the tray.

To eliminate host/guest system Python dependencies (`python3-dbus`, `python3-gi`, `gir1.2-gdkpixbuf-2.0`), `wayport v0.3.0` is a **modular Python package (`src/wayport/`)** compiled into a **single self-contained Nuitka `--mode=onefile` ELF binary**. The only runtime dependency on the host and guest/remote machine is `waypipe`. The same ELF binary runs the host CLI (`list`, `export`, `run`, `remove`, `tray-daemon`, `install-guest`, `doctor`, `config`), the guest control daemon, the guest wrapper, and the guest tray agent; `wayport install-guest` **self-deploys** the outer ELF binary itself into the guest.

### Compiled Single-Binary Path Resolution & Self-Deploy

Under Nuitka `--mode=onefile` on Linux (`OnefileBootstrap.c`), the outer single-file ELF unpacks its standalone payload into `{CACHE_DIR}/wayport/{VERSION}/` and execs the inner `wayport.bin`:

* `sys.executable` points to the **unpacked inner binary** (`~/.cache/wayport/0.3.0/wayport.bin`), which is **not** standalone (it requires sibling `.so` libraries in the cache directory).
* `sys.argv[0]` is set by the Nuitka bootstrap to the **exact absolute path of the outer self-contained ELF binary** (`/home/user/.local/bin/wayport`, `dist/wayport`, …).

`wayport.is_compiled_binary()` and `wayport.resolve_compiled_binary_path()` (`src/wayport/__init__.py`) detect a compiled/frozen process (`"__compiled__" in globals()` or `sys.frozen`) and return the outer `sys.argv[0]` ELF path (falling back to `sys.executable` only when `argv[0]` is not a file). All five compiled-binary callers use this helper:

* `transport/ssh_transport.py` (`_deploy_guest_binary` / `_deploy_compiled_binary`): deploys `compiled_bin.read_bytes()` over SSH after checking guest `uname -m`, atomically replacing the guest's `~/.local/bin/wayport`.
* `host/exporter.py` (`install_local_guest_components`): atomically installs `compiled_bin.read_bytes()` locally (skipping the copy entirely when `compiled_bin == target_bin.resolve()`).
* `host/systemd.py` (`resolve_host_wayport_cmd`): host systemd units and exported `.desktop` launchers execute the outer ELF path.
* `guest/daemon.py` (`self_wayport_cmd`) and `guest/wrapper.py` (`_resolve_self_wayport_cmd`): nested helpers (`guest wrapper`, `guest tray-agent`) re-invoke the outer ELF path.

`scripts/build_binary.py` computes a deterministic 12-hex-character source digest of `src/wayport/**/*.py`, copies `src/wayport` into `<build-dir>/staged_src/wayport`, injects `_EMBEDDED_BUILD_ID = "<digest>"` only in the staged `__init__.py` (never dirtying `src/`), compiles with Nuitka `--mode=onefile --deployment --onefile-cache-mode=cached --onefile-tempdir-spec={CACHE_DIR}/wayport/{VERSION}`, and runs post-build ELF smoke tests (`--version`, `config show --json`, `-m ssh -c zstd config show --json`, `guest wrapper --inner -c none ... /bin/sh -c 'exit 42'`, `guest daemon --oneshot` ping). The `--deployment` flag is required so Nuitka 4.x disables its development-time `self-execution` argv guard (which otherwise aborts on `-c`/`-m` before Python starts). `get_build_id()` returns the embedded id in compiled builds and the deterministic source digest in source checkouts; mismatched guest `build_id` triggers automatic re-deployment.

---

## 2. High-Level Component Topology & Module Layout

`src/wayport/` splits responsibilities into a **Control Plane** (listing apps, reading `.desktop`/icons, deploying the guest binary, triggering launches) and a **Data Plane** (Wayland protocol frames + System Tray / Notifications JSON stream).

```mermaid
flowchart TB
    subgraph Binary["Compiled Nuitka --mode=onefile ELF (wayport)"]
        ENTRY["__main__.py<br/>run_entrypoint(): SIGPIPE=SIG_IGN, line-buffered stdio"]
        CLI["cli.py<br/>list / export / run / remove / tray-daemon /<br/>install-guest / doctor / config / guest *"]
        CFG["config.py + constants.py<br/>XDG HostPaths, config.toml msgspec models,<br/>5-level RuntimeConfig precedence"]
        PROTO["protocol.py<br/>msgspec JSON-RPC schemas (Control + Tray)"]
        DESK["desktop.py<br/>.desktop parsing, --mimetypes filter, icons"]
        SSH["ssh.py<br/>ControlMaster base cmd, remote quoting,<br/>source bundle + guest wrapper render"]
    end

    subgraph Host["Host side (src/wayport/host/ + transport/)"]
        EXP["exporter.py<br/>list / export_bundle / remove / install-guest"]
        RUN["runner.py<br/>run_guest_application (vsock/hybrid/ssh)"]
        SYS["systemd.py<br/>per-VM tray + guest daemon units"]
        DOC["doctor.py<br/>host + guest diagnostics (BUG-10)"]
        TRAYD["tray_daemon.py<br/>asyncio + dbus-fast + Pillow<br/>StatusNotifierItem / DbusMenu / notifications"]
        TBASE["transport/base.py<br/>TransportBackend ABC"]
        TVS["transport/vsock_transport.py<br/>VsockControlTransport"]
        TSSH["transport/ssh_transport.py<br/>SSHControlTransport + atomic self-deploy"]
        BRIDGE["stream_bridge.py<br/>accept_verified_vsock (SEC-1),<br/>boundary-safe Wayland wire masking"]
    end

    subgraph Guest["Guest side (src/wayport/guest/)"]
        GDEMON["daemon.py<br/>wayport guest daemon<br/>AF_VSOCK :5000 / --oneshot / --stdio"]
        GWRAP["wrapper.py<br/>wayport guest wrapper<br/>PR_SET_CHILD_SUBREAPER, singleton takeover"]
        GPORTAL["portals.py<br/>PortalSessionLease, portal routing"]
        GPROC["proc.py<br/>zero-fork /proc inspection"]
        GTRAY["tray_agent.py<br/>asyncio + dbus-fast SNI/Notifications/<br/>ScreenSaver agent"]
    end

    KWIN["Host KWin + KDE Panel + KNotify"]
    WP_C["Host waypipe client"]
    WP_S["Guest waypipe server"]
    G_APP["Guest GUI Application"]

    ENTRY --> CLI
    CLI --> CFG
    CLI --> EXP
    CLI --> RUN
    CLI --> TRAYD
    CLI --> DOC
    EXP --> TBASE
    RUN --> TBASE
    EXP --> SYS
    EXP --> DESK
    TBASE --> TVS
    TBASE --> TSSH
    TSSH --> SSH
    TSSH --> PROTO
    TVS --> PROTO
    RUN --> BRIDGE
    GWRAP --> GPROC
    GWRAP --> GPORTAL
    GDEMON --> GWRAP
    GDEMON --> GTRAY
    GTRAY --> PROTO
    TRAYD --> PROTO

    TVS -. "AF_VSOCK :5000 (peer_cid verified)" .-> GDEMON
    TSSH -. "SSH ControlMaster (control + self-deploy) /<br/>direct ssh (hybrid/tray streams)" .-> GDEMON
    RUN <== "AF_VSOCK :5100..5999 or ssh -R AF_UNIX" ==> WP_S
    BRIDGE <--> WP_C
    WP_C <--> KWIN
    WP_S --> G_APP
    TRAYD <== "AF_VSOCK :5001 or SSH stdio" ==> GTRAY
    TRAYD <--> KWIN
```

| Module | Responsibility |
| :--- | :--- |
| `__init__.py`, `__main__.py` | Version `0.3.0`, build id, compiled-binary path resolution, SIGPIPE-safe entrypoint |
| `constants.py` | Transport/default constants, Wayland wire masks, exception hierarchy |
| `config.py` | XDG path resolution, strict `msgspec` `config.toml` models, `RuntimeConfig` precedence |
| `protocol.py` | Typed `msgspec` Control + Tray wire schemas and JSONL framing |
| `desktop.py` | XDG shadowing-aware `.desktop` discovery, `Exec=` rewriting, `--mimetypes` filtering, icon validation |
| `ssh.py` | OpenSSH option/ControlMaster command builder, remote path quoting, source bundle + guest wrapper rendering |
| `stream_bridge.py` | Verified `AF_VSOCK` accept (`SEC-1`), boundary-safe streaming masker (`PERF-3`), host `waypipe` version detection (`detect_host_waypipe_version`, `should_mask_legacy_waypipe_protocols`) |
| `cli.py` | Symmetric argparse CLI with lazily imported subcommand dispatch |
| `transport/base.py` | `TransportBackend` / `StreamingSession` ABCs and response decoding |
| `transport/ssh_transport.py` | SSH control transport, ControlMaster multiplexing, atomic self-deploy, streaming sessions |
| `transport/vsock_transport.py` | Pure `AF_VSOCK` control transport with JSON-RPC over VSOCK |
| `host/exporter.py` | `list`, batched `export_bundle`, exact `remove`, local/remote `install-guest` |
| `host/runner.py` | Event-driven `run_guest_application` for `vsock`/`hybrid`/`ssh`, bridge + SSH forwarding |
| `host/systemd.py` | Host tray + guest daemon systemd user unit rendering and lifecycle |
| `host/doctor.py` | Host & guest diagnostics across `hybrid`/`vsock`/`ssh` (`BUG-10`) |
| `host/tray_daemon.py` | `asyncio` + `dbus-fast` + `Pillow` host tray/notification bridge daemon (`SEC-1` peer CID) |
| `guest/daemon.py` | Unified guest control daemon (`AF_VSOCK :5000` with `peer_cid` checks, `--oneshot`, `--stdio`) |
| `guest/wrapper.py` | Python guest wrapper: portals, singleton takeover, subreaper wait loop, Electron/Chromium flags |
| `guest/portals.py` | Multi-session-safe `xdg-desktop-portal` routing with lease files and `portals.conf.wayport-bak` backup |
| `guest/proc.py` | Zero-fork `/proc` inspection, `PR_SET_CHILD_SUBREAPER`, singleton takeover |
| `guest/tray_agent.py` | `asyncio` + `dbus-fast` guest `StatusNotifierWatcher`, Notifications, ScreenSaver agent |

---

## 3. Transport Modes

`wayport` supports three first-class transport modes selectable via `--mode` (`-m`), `WAYPORT_MODE`, a `[targets.<name>]` profile, or `[defaults].mode` in `~/.config/wayport/config.toml`.

> **Why host `waypipe 0.8.x` still supports both `hybrid` and pure `vsock`:** C-based `waypipe 0.8.x` (shipped on Ubuntu 24.04 / LTS hosts) does not have a `--vsock` flag, whereas Rust `waypipe 0.10+/0.11+` in modern guests does. Because `wayport` opens the host `AF_VSOCK` listener directly in Python and bridges `AF_VSOCK ↔ AF_UNIX` in memory to host `waypipe client`, **both `hybrid` and pure `vsock` modes work seamlessly even with `waypipe 0.8.x` on the host** (while also enabling wire-level `zwp_idle_inhibit_manager_v1` masking).

| Mode | Control Plane | Wayland Data Plane | Tray & Notifications Data Plane | Requirements |
| :--- | :--- | :--- | :--- | :--- |
| **`hybrid`** *(default)* | SSH (`BatchMode=yes` + `ControlMaster`) | `AF_VSOCK` (`:5100..5999`) → Host `AF_UNIX` bridge | `AF_VSOCK` (`:5001`), launched via SSH | `sshd` in guest + `vhost_vsock` on host + Virtio VSOCK device (`<cid auto="yes"/>` is sufficient) |
| **`vsock`** *(alias: `socket`)* | `AF_VSOCK` JSON-RPC (`:5000` to `wayport guest daemon`) | `AF_VSOCK` (`:5100..5999`) → Host `AF_UNIX` bridge | `AF_VSOCK` (`:5001`), launched via `:5000` RPC | `vhost_vsock` + Virtio VSOCK (recommended pinned `<cid auto="no" address="3"/>`) + `wayport-guest.service` in guest (**no SSH / no NIC required**) |
| **`ssh`** | SSH (`BatchMode=yes` + `ControlMaster`) | `ssh -R <guest_unix>:<host_sock>` Unix socket tunnel | SSH `stdin`/`stdout` (`wayport guest tray-agent --stdio`) | `sshd` with `AllowStreamLocalForwarding yes` (**no VSOCK / no KVM required**) |

### 3.1 SSH `ControlMaster` Multiplexing

`SSHControlTransport` and `host/runner.py` build SSH commands with `wayport.ssh.build_ssh_base_cmd()`:

* **Short-lived control RPCs, self-deploy, and pure `ssh` mode sessions** (`ping`, `list_apps`, `get_desktop`, `get_icon`, `export_bundle`, remote `install-guest`, and `host/runner.py`'s `ssh -R` tunnel) enable multiplexing via `ControlMaster=auto`, `ControlPersist=60`, and a deterministic short `ControlPath` in `${XDG_RUNTIME_DIR}/wayport/cm-<12-hex>.sock` (kept under `MAX_UNIX_SOCKET_PATH_BYTES = 95` to stay within `sun_path` limits). This removes repeated SSH handshakes (~4× faster control latency).
* **Long-lived `hybrid` streaming control and tray sessions** (`SSHControlTransport.start_app_session`, `start_tray_session`, and `host/tray_daemon.py` SSH `stdio`) explicitly disable multiplexing (`ControlMaster=no`, `ControlPath=none`) so persistent control/tray streams never stall behind a shared master.
* All commands enforce `BatchMode=yes`, `ConnectTimeout`, `ServerAliveInterval`/`CountMax`, plus user `ssh_extra_options`; `close_control_master()` performs a best-effort `ssh -O exit`.

### 3.2 `hybrid` Mode Launch Sequence

```mermaid
sequenceDiagram
    participant HostCLI as Host wayport
    participant HostWP as Host waypipe client
    participant Bridge as Host SocketStreamBridge
    participant SSH as Guest sshd
    participant GuestWrap as Guest wayport guest wrapper + waypipe server

    HostCLI->>HostWP: Start `waypipe -c none --no-gpu -s <unix_sock> client`
    HostCLI->>Bridge: Bind host AF_VSOCK (CID_ANY, port 51xx)
    HostCLI->>Bridge: accept_verified_vsock(expected_cid) (SEC-1)
    HostCLI->>SSH: `ssh -o ControlMaster=no ... wayport guest wrapper --vsock-port 51xx -- <app>`
    SSH->>GuestWrap: Spawn wrapper -> `waypipe --vsock -s 51xx server`
    GuestWrap->>Bridge: Connect AF_VSOCK (Host CID 2, port 51xx)
    Bridge->>HostWP: Connect AF_UNIX (<unix_sock>)
    Note over Bridge,HostWP: Bidirectional 256 KiB pump<br/>Masks zwp_idle_inhibit_manager_v1 (Host -> Guest)
    GuestWrap->>GuestWrap: Configure portals, launch app, subreaper wait loop
```

### 3.3 `vsock` (Pure Socket) Mode Launch Sequence

```mermaid
sequenceDiagram
    participant HostCLI as Host wayport
    participant HostWP as Host waypipe client
    participant Bridge as Host SocketStreamBridge
    participant GuestDaemon as Guest wayport guest daemon (:5000)
    participant GuestWrap as Guest wayport guest wrapper + waypipe server

    HostCLI->>HostWP: Start `waypipe -c none --no-gpu -s <unix_sock> client`
    HostCLI->>Bridge: Bind host AF_VSOCK (CID_ANY, port 51xx)
    HostCLI->>GuestDaemon: Connect AF_VSOCK (Guest CID, port 5000)
    Note over GuestDaemon: Verifies peer_cid in {VMADDR_CID_HOST (2), VMADDR_CID_LOCAL (1)}
    HostCLI->>GuestDaemon: JSON-RPC {"op":"run","vsock_port":51xx,"cmd":[...]}
    GuestDaemon->>GuestWrap: Spawn wrapper in new process group
    GuestWrap->>Bridge: Connect AF_VSOCK (Host CID 2, port 51xx)
    Bridge->>HostWP: Connect AF_UNIX (<unix_sock>)
    GuestDaemon-->>HostCLI: Stream {"event":"stdout"|"stderr"} and {"event":"exit","code":0}
    Note over HostCLI,GuestDaemon: If host disconnects, guest daemon<br/>terminates the wrapper process group
```

### 3.4 `ssh` (Pure SSH) Mode Launch Sequence

```mermaid
sequenceDiagram
    participant HostCLI as Host wayport
    participant HostWP as Host waypipe client
    participant Proxy as Optional Host AF_UNIX Proxy
    participant SSH as OpenSSH Client (`ssh -R`)
    participant GuestWrap as Guest wayport guest wrapper + waypipe server

    HostCLI->>HostWP: Start `waypipe -c lz4 --no-gpu -s <wp_sock> client`
    opt compression == "none" and masks active
        HostCLI->>Proxy: Bind local AF_UNIX proxy -> <wp_sock>
    end
    HostCLI->>SSH: `ssh -o ExitOnForwardFailure=yes -R <remote_sock>:<local_sock> wayport guest wrapper --unix-sock <remote_sock> -- <app>`
    SSH->>GuestWrap: Bind remote AF_UNIX <remote_sock> and spawn wrapper
    GuestWrap->>SSH: `waypipe -s <remote_sock> server` connects to <remote_sock>
    SSH->>HostWP: Forward stream over encrypted SSH channel
```

---

## 4. Wire Protocols (`msgspec` JSON-RPC)

All Control and Tray wire messages are typed `msgspec.Struct` dataclasses encoded as compact UTF-8 newline-delimited JSON (`msgspec.json.encode` + `\n`).

### 4.1 Control Plane JSON-RPC (`AF_VSOCK` Port `5000`, SSH `--oneshot`, or `--stdio`)

| Operation (`op`) | Request Fields | Response / Stream |
| :--- | :--- | :--- |
| `ping` | `{}` | `{"ok": true, "version": "0.3.0", "build_id": "<12-hex>", "arch": "x86_64", "uid": 1000, "runtime_dir": "/run/user/1000", "vsock_cid": 3, "capabilities": ["export_bundle", "run", "start_tray", "vsock_cid"]}` |
| `list_apps` | `{}` | `{"ok": true, "apps": [{"id": "...", "name": "..."}, ...]}` |
| `get_desktop` | `{"app_id": "google-chrome"}` | `{"ok": true, "content": "[Desktop Entry]\n..."}` or `{"ok": false, "error": "..."}` |
| `get_icon` | `{"icon_name": "google-chrome"}` | `{"ok": true, "ext": ".svg", "b64": "..."}` or `{"ok": false, "error": "..."}` |
| `export_bundle` | `{"app_ids": ["firefox", "..."]}` | `{"ok": true, "items": [{"app_id", "desktop_content", "icon_name", "icon": {"ext", "b64"}\\|null}], "missing": [...]}` (single batched RPC, `PERF-5`) |
| `run` | `{"cmd": [...], "vsock_port": 5100\\|null, "unix_sock": null, "compression": "none", "no_gpu": true, "expect_tray": false, "env": {}, "enable_portal_routing": true, "enable_singleton_takeover": true, "vulkan_use_lvp": true, "guest_locale": "C.UTF-8", "debug": false}` | Streaming events: `{"ok": true, "event": "started", "pid": ...}`, `{"event": "stdout"\\|"stderr", "data": "..."}`, `{"event": "exit", "code": 0}`, or `{"event": "error", "error": "..."}`. Host may send `{"op": "terminate"}` or close the socket to terminate the guest process group. |
| `start_tray` | `{"vsock_port": 5001, "debug": false}` | Streaming events: `started`, `stderr`, `exit`. Tied to control socket lifetime. |
| `terminate` | `{}` | Sent by the host on an active streaming session to stop the guest process group. |

`ping` carries the **`build_id`**, **`arch`**, and **`vsock_cid`** (read from the guest's `/dev/vsock` via `ioctl(IOCTL_VM_SOCKETS_GET_LOCAL_CID)`). `ensure_guest_ready()` compares `build_id` with the host's `get_build_id()`, and `SSHControlTransport` atomically self-deploys the guest binary when the build id is missing/stale or after a VM snapshot revert. `wayport` guests report capabilities so the host uses the batched `export_bundle` RPC when available and falls back to per-app `get_desktop`/`get_icon` RPCs otherwise.

### 4.2 System Tray & Notifications Bridge Protocol (`AF_VSOCK` Port `5001` or SSH `stdio`)

* **Guest → Host:** Newline-delimited JSON prefixed with `TRAY_JSON:` so diagnostic stderr never corrupts the protocol stream (decoded via `encode_tray_event` / `try_decode_tray_line`).
  * `{"event": "item_added", "key": ":1.42/StatusNotifierItem", "state": {...}, "menu": {...}}`
  * `{"event": "item_updated", "key": "...", "state": {...}}` (omits `ThemeFiles` when icon hash is unchanged)
  * `{"event": "menu_updated", "key": "...", "menu": {"revision": N, "root": {...}}}`
  * `{"event": "item_removed", "key": "..."}`
  * `{"event": "notify", "id": N, "app_name": "...", "app_icon": "...", "summary": "...", "body": "...", "timeout": -1}`
* **Host → Guest:** Newline-delimited JSON commands forwarded to guest D-Bus objects asynchronously:
  * `Activate`, `SecondaryActivate`, `ContextMenu`, `Scroll`, `ProvideXdgActivationToken` (SNI)
  * `AboutToShow`, `MenuEvent` (`com.canonical.dbusmenu`)

---

## 5. Wayland Pipeline, VirGL & Protocol-Aware Global Masking

### Why `waypipe -c none --no-gpu` + VirGL in KVM?

On KVM guests using `virtio_gpu` with `+virgl -resource_blob -host_visible`, allowing `waypipe` to capture raw DMABUF file descriptors forces synchronous `TRANSFER_FROM_HOST_3D` hypercalls and uncached `gbm_bo_map` readbacks, causing severe frame-pacing stutter. Passing `--no-gpu` to `waypipe` keeps Mesa VirGL OpenGL acceleration active inside the guest while exporting the final composited surface via cached `wl_shm` over zero-compression `vhost-vsock`.

In pure `ssh` mode over TCP/LAN/VPN/WAN (for physical remote Linux PCs, workstations, servers, or containers without KVM), network bandwidth is typically the bottleneck rather than CPU:
* `compression_ssh` defaults to `"lz4"` for low-latency streaming over gigabit LAN, Wi-Fi, or local VPNs (WireGuard/Tailscale).
* For bandwidth-constrained WAN links, `--compression zstd` significantly reduces wire traffic at modest CPU cost.
* When targeting a **physical remote Linux PC**, `vulkan_use_lvp = false` lets Vulkan applications use the remote machine's hardware GPU ICD; `enable_singleton_takeover = false` and `enable_portal_routing = false` avoid disturbing a shared physical desktop session.

### `WMC_PROTO`-Aware Wayland Global Masking (`PERF-3`)

When `compression == "none"`, `pump_socket_stream()` inspects the Host → Guest Wayland stream (where `wl_registry.global` advertisements flow). The masking policy is `waypipe` wire-protocol (`WMC_PROTO`) version–aware: `wayport doctor` parses `waypipe --version` via `parse_waypipe_version()` and explains legacy `< 0.10` behavior, while `RuntimeConfig.effective_mask_*` gates masking on `compression == "none"`:

1. **Idle-inhibit masking (`mask_idle_inhibit = true`):** Replaces the 27-byte ASCII interface name:
   ```text
   zwp_idle_inhibit_manager_v1  (27 bytes)
               │
               ▼
   zwp_idle_inhibit_disabledv1  (27 bytes, identical length & padding)
   ```
2. **Legacy host `waypipe < 0.10` compatibility (`mask_legacy_waypipe_protocols = true`):** When talking to legacy C `waypipe < 0.10` (e.g. `0.8.6` on Ubuntu 24.04) with a modern Rust `waypipe 0.10+/0.11+` guest, `build_protocol_masks()` also enables length-prefixed (`<uint32 len+1><name>\0`) `wl_registry.global` masks for newer protocols with FD/object tracking unknown to `0.8.x` (`ext_data_control_manager_v1`, `wp_color_manager_v1`, `xdg_toplevel_icon_manager_v1`, `wl_fixes`, `wp_linux_drm_syncobj_manager_v1`, `wp_security_context_manager_v1`, `ext_image_copy_capture_manager_v1`), preventing cross-version wire desynchronization (e.g. `invalid method 2048`). `host/runner.py` calls `detect_host_waypipe_version()` (cached `waypipe --version` probe) and `should_mask_legacy_waypipe_protocols()` so these 7 masks are only enabled when the host `waypipe` is detected as `< 0.10`; on modern `waypipe 0.10+/0.11+`, `ext_data_control_manager_v1` (portal clipboard) and `xdg_toplevel_icon_manager_v1` (native window icons) stay available.

Because `recv()` may split a masked string across two consecutive chunks, `pump_socket_stream()` (`PERF-3`) retains only the **longest suffix of the current chunk that is an exact proper prefix** of any active needle in a `pending` carryover buffer:
* On normal chunks, `keep == 0` and all bytes are forwarded immediately with **zero added latency**.
* If a packet happens to end in a prefix byte, a short `select()` flush timeout (`STREAM_MASK_FLUSH_TIMEOUT_SEC = 0.005`, 5 ms) flushes `pending` immediately when no follow-up bytes arrive so synchronous Wayland roundtrips never stall.
* On EOF, any buffered trailing prefix is flushed before `SHUT_WR`.
* All socket writes use `SIGPIPE = SIG_IGN` (set in `run_entrypoint()`, never `SIG_DFL`) and `MSG_NOSIGNAL` so peer-closed connections raise catchable `BrokenPipeError` instead of terminating the bridge process.

Both sockets in a bridged pair are closed deterministically once both pump threads finish via a thread-safe reference count, eliminating file descriptor leaks.

---

## 6. System Tray, Headless VMs & Portal Routing (`asyncio` + `dbus-fast` + `Pillow`)

### Host Tray Daemon & Guest Tray Agent

The host tray daemon (`host/tray_daemon.py`) and guest tray agent (`guest/tray_agent.py`) are pure-Python `asyncio` services built on **`dbus-fast`** (`MessageBus`, `ServiceInterface`, `Variant`) and **`Pillow`** (icon rasterization). No `python3-dbus`, `python3-gi`, GLib main loop, or `gdk-pixbuf` is required on either side.

* **Guest agent (`wayport guest tray-agent --vsock <PORT>` or `--stdio`):**
  * **`org.kde.StatusNotifierWatcher`:** Claimed automatically if no desktop watcher (e.g. `kded6`) owns the name, allowing apps to register tray icons in **100% headless VMs** (`sddm` disabled).
  * **`org.freedesktop.Notifications`:** Replies in `<0.1ms` (avoiding 60–85s `libnotify` timeouts) and forwards notifications to the host KDE notification daemon.
  * **`org.freedesktop.ScreenSaver`:** Replies in `<0.1ms` to `Inhibit`/`UnInhibit` calls without blocking host sleep.
  * **Icon extraction & caching:** Serializes SNI icons/pixmaps and theme files (path-traversal-safe, capped by `TRAY_MAX_THEME_FILES` / `TRAY_MAX_ICON_BYTES`, refusing recursive dumps of system icon roots under `/usr/share/icons`) with per-item icon hashes so unchanged icons are not retransmitted.
  * **Menu-gated tray-quit watchdog:** When a tray icon unregisters within `TRAY_QUIT_WINDOW_SEC` (5s) after a `MenuEvent` (e.g. clicking "Quit"), the agent waits `TRAY_QUIT_WATCHDOG_DELAY_SEC` (0.8s) and terminates lingering `WAYPORT_INSTANCE_ID` helpers. Non-menu tray disappearances do not kill the app.
* **Host daemon (`wayport tray-daemon`, per-VM `wayport-tray-<vm>.service`):**
  * Listens on `AF_VSOCK` port `5001` (verifying the accepted peer CID via `accept_verified_vsock()` — `SEC-1`) or attaches over SSH `stdio`.
  * Exports proxied `org.kde.StatusNotifierItem` / `com.canonical.dbusmenu` objects on the host session bus using `dbus-fast`, rasterizing theme icons to ARGB32 pixmaps via `Pillow` (vectorized RGBA→ARGB32 conversion) and forwarding activate/menu commands back to the guest agent.
  * `ensure_tray_service_running()` never overwrites an already-active unit for that VM and inspects active `wayport-tray-*.service` units via `find_conflicting_active_tray_service()` so two daemons never collide on the same `AF_VSOCK` tray port (use `--no-tray` for ephemeral runs or `--tray-port <PORT>` for simultaneous VMs).

### KDE FileChooser Portal Routing (`guest/portals.py`)

When `enable_portal_routing = true`, `guest/wrapper.py` creates a `PortalSessionLease` per session (multi-session safe with advisory `fcntl.flock` around `acquire()`/`close()` and lease files in `${XDG_RUNTIME_DIR}/wayport/portal-sessions/`):

* Backs up a pre-existing user `~/.config/xdg-desktop-portal/portals.conf` to `portals.conf.wayport-bak` and writes a wayport-managed `portals.conf` (marked `# Managed by wayport`) with `default=kde`, `FileChooser=kde`, `Settings=kde`, `Secret=kwallet`, and `Inhibit`/`Notification`/`Background`/`GlobalShortcuts` set to `none` (no `gtk`/`gnome-keyring` fallback activation errors).
* Writes both systemd drop-ins `~/.config/systemd/user/xdg-desktop-portal.service.d/wayport.conf` and `~/.config/systemd/user/plasma-xdg-desktop-portal-kde.service.d/wayport.conf` from the canonical `PORTAL_ACTIVATION_ENV` tuple (`WAYLAND_DISPLAY=wayland-host`, `XDG_SESSION_TYPE=wayland`, `QT_QPA_PLATFORM=wayland;offscreen`, `QT_QPA_PLATFORMTHEME=kde`, `QT_WAYLAND_RECONNECT=1`, `XDG_CURRENT_DESKTOP=KDE`, `KDE_SESSION_VERSION=6`).
* Because `kwalletd6`, `ksecretd`, `ksecretprompter`, `kded6`, and `kdeconnectd` are spawned directly by `dbus-daemon --session` (their `.service` files lack `SystemdService=`), `acquire()` also runs `systemctl --user unmask ...`, `systemctl --user set-environment ...`, and `dbus-update-activation-environment --systemd ...` so D-Bus-activated daemons inherit the same Wayland/KDE environment (with Qt's `wayland;offscreen` fallback preventing headless `SIGABRT` core dumps).
* Points `${XDG_RUNTIME_DIR}/wayland-host` to the active `waypipe` socket and keeps it pinned while the target is a live Unix socket owned by a live lease: additional sessions joining the same host attach with **zero** `systemctl` restarts and zero `dbus-update-activation-environment` calls as long as the portal D-Bus probe (`org.freedesktop.DBus.Properties.Get("org.freedesktop.portal.FileChooser", "version")` via `dbus-fast`) reports ready. When a restart is needed, `acquire()` performs a bounded synchronous `systemctl --user restart plasma-xdg-desktop-portal-kde.service xdg-desktop-portal.service` and polls the portal until `FileChooser` responds (`PORTAL_READY_TIMEOUT_SEC = 2.0`).
* On exit, `close()` checks whether another live session still holds a lease; if so it atomically re-points `wayland-host` to the best surviving live socket, restarts both portal services synchronously, and waits for readiness without removing `portals.conf` or drop-ins. On the last session it removes `wayland-host`, restores `portals.conf.wayport-bak` (or deletes the wayport-managed file), removes both drop-ins, and resets the activation environment: a real local `wayland-0` socket gets `WAYLAND_DISPLAY=wayland-0` / `QT_QPA_PLATFORM=wayland` plus `try-restart`, while a headless VM unsets all `PORTAL_ACTIVATION_ENV` keys in systemd, resets `dbus-daemon` to `WAYLAND_DISPLAY=` / `QT_QPA_PLATFORM=wayland;offscreen`, and stops both portal services (never `try-restart` headlessly). `install.sh --uninstall` performs the same guarded cleanup (only when `systemctl --user show-environment` reports `WAYLAND_DISPLAY=wayland-host`).

---

## 7. Process Lifecycle & Deterministic Teardown

1. **Python guest wrapper (`guest/wrapper.py`) replacing the Bash wrapper (`PERF-1`, `PERF-2`, `BUG-5`):**
   * Outer mode launches `waypipe` (native `--vsock` if supported, otherwise an in-process `AF_UNIX → AF_VSOCK` `SocketStreamBridge` fallback) and re-invokes the outer ELF binary with `guest wrapper --inner`.
   * Inner mode marks itself a child subreaper with **`prctl(PR_SET_CHILD_SUBREAPER, 1)`** (`set_child_subreaper()` in `guest/proc.py`, `PERF-1`), so orphaned app descendants are reparented to the wrapper and reaped without the legacy Bash `ps`/`grep` fork storm.
   * **Gated notification readiness (`PERF-2`):** `wait_for_notification_service()` runs only when `--expect-tray` is set, bounded by `NOTIFICATION_WAIT_TIMEOUT_SEC` (2s), polling `org.freedesktop.Notifications` ownership over `dbus-fast`.
   * **Zero-fork `/proc` singleton takeover (`BUG-6`):** `takeover_conflicting_singletons()` skips non-GUI interpreters (`sh`, `python3`, `node`, …), protects the wrapper's ancestor chain, reads `/proc/<pid>/environ`/`comm`/`exe` directly for same-UID processes, and terminates only conflicting local-only instances lacking `WAYPORT_SESSION=1` or pointing to a dead Wayland socket.
   * **Exact `WAYLAND_DISPLAY` holder lookup (`BUG-5`):** `find_wayland_display_holders()` matches `WAYLAND_DISPLAY` exactly (excluding the wrapper and its parent `waypipe server`, which is never killed) for D-Bus-activated apps spawned outside the process tree. `get_ancestor_pids()` walks `/proc/<pid>/status` `PPid:` lines so the entire ancestor chain (Nuitka onefile bootstrap parent, invoking shell, test runner) is excluded from singleton takeover and from the D-Bus-activation wait loop. Immediately before `subprocess.Popen(app_cmd)`, `_run_inner_command()` snapshots all pre-existing `WAYLAND_DISPLAY` holder PIDs into `baseline_excluded_pids`; only a **new** holder PID appearing after `Popen` keeps the session alive.
   * **Event-driven wait loop & exact exit codes (`PERF-1`):** `_run_inner_command()` waits via `os.waitpid(-1, ...)`; after the primary process exits it terminates lingering children (SIGTERM → SIGKILL) — except fast-forking launchers (`< FAST_FORK_THRESHOLD_SEC`), whose reparented children keep the session alive until they exit; crashpad-only remainders are terminated.
2. **Session tagging & host process-group teardown:** Every launched session exports `WAYPORT_SESSION=1` and `WAYPORT_INSTANCE_ID="wp-<pid>-<ns>"`. On the host, `waypipe client` is spawned in its own session (`start_new_session=True`) and terminated via `os.killpg` so forked `waypipe` worker processes exit immediately with zero lingering descriptors.
3. **Automatic Electron/Chromium detection & `wl_shm` `ready-to-show` workaround:** In addition to the host-side `chromium_binaries` allowlist, the guest wrapper inspects the resolved executable directory for `resources/app.asar`, `icudtl.dat`, or `chrome_crashpad_handler` (`AUTO_DETECT_ELECTRON = True`) and appends `--ozone-platform=wayland` and `--password-store=kwallet6`. For Electron apps (such as Qoder) that create a hidden `BrowserWindow({ show: false })` and deadlock waiting on `ready-to-show` in `wl_shm` (`--no-gpu`) mode, `electron_shm_nudge_apps` triggers a single lightweight, flag-free second-instance activation nudge (`env -u DISPLAY`) after `electron_shm_nudge_delay_sec`, revealing the window at full native `wl_shm` frame rates. If such an app exits `0` quickly with only wayport's injected flags (no non-injected user CLI arguments) while another live wayport instance holds a live `WAYLAND_DISPLAY` socket (`has_other_live_wayport_instance()` in `guest/proc.py`), `_run_inner_command()` performs one bare flag-free re-activation invocation with `DISPLAY` stripped so strict single-instance handlers (e.g. Qoder 0.6.1+) raise/focus their existing window.
4. **Host runner coordination (`PERF-5`):** `host/runner.py` is event-driven (no polling sleeps): a session reader thread consumes `StreamingSession.iter_events()`, process watcher threads wait on `waypipe client`/`ssh`, and `_RunCoordinator`'s self-pipe wakes the main loop on completion or `SIGINT`/`SIGTERM` (returning `128 + signum`).
5. **Guest daemon session handler:** The guest daemon spawns `guest wrapper` / `guest tray-agent` in new process groups, streams `stdout`/`stderr`/`exit` events, watches the control socket for `terminate` or EOF, and terminates the process group (`SIGTERM` → `SIGKILL`) when the host disconnects.

---

## 8. Security Model

* **Kernel `peer_cid` authentication on all `AF_VSOCK` listeners (`SEC-1`):**
  * `guest/daemon.py` inspects the kernel-provided peer CID on every `accept()` and rejects any connection whose CID is not `VMADDR_CID_HOST` (`2`) or `VMADDR_CID_LOCAL` (`1`).
  * `host/tray_daemon.py` (`AFVsockListener`) and `host/runner.py` bridges accept guest connections only through `stream_bridge.accept_verified_vsock(expected_cid=...)`, closing and logging connections from unexpected peer CIDs; dynamic CIDs are re-resolved per cycle (e.g. after VM reboot).
* **Self-deploy integrity:** The host embeds a deterministic source `build_id` into the compiled ELF; `install-guest` / SSH deployment verifies guest `uname -m` against the host binary architecture and atomically replaces `wayport` via temp-file + `mv -f`. Source-mode deployment ships a deterministic `tar.gz` of `wayport/**/*.py` extracted atomically.
* **Strict schema validation:** `config.toml` and all Control/Tray wire payloads are decoded with `msgspec` structs (`forbid_unknown_fields=True` for config), rejecting unknown fields and malformed payloads.
* **Path traversal prevention:** `sync_theme_files_safe()` rejects absolute paths, `..` segments, and any resolved target outside `HOST_TRAY_ICONS_DIR/<item_hash>`. Icon payloads accept only `.svg`/`.png`/`.xpm` within size caps.
* **Safe argument passing:** All remote SSH helper invocations quote paths with `shlex.quote` / `quote_remote_guest_path`; user/desktop data is passed via `argv` and JSON-RPC — never interpolated into shell or Python source code.
* **Isolated SSH channels:** Control commands, self-deploy, and pure `ssh` tunnels use `BatchMode=yes`, `ConnectTimeout`, `ServerAliveInterval`, and managed `ControlMaster`; long-lived `hybrid` control and SSH `stdio` tray streams use `ControlMaster=no` to avoid multiplexing head-of-line stalls and password prompt hangs.

---

## 9. Configuration Hierarchy

Settings are stored in `$XDG_CONFIG_HOME/wayport/config.toml` (default `~/.config/wayport/config.toml`) and merged in strictly defined precedence order (`--config PATH` / `WAYPORT_CONFIG` select an alternate file):

```text
1. CLI flags (--mode, --target, --cid, --compression, --no-gpu/--gpu,
              --control-port, --tray-port, --no-tray, --mimetypes, --debug, --config)
       │ overrides
2. WAYPORT_* environment variables (WAYPORT_MODE, WAYPORT_TARGET, WAYPORT_CID,
              WAYPORT_COMPRESSION, WAYPORT_NO_GPU, WAYPORT_MIMETYPES,
              WAYPORT_AUTO_START_TRAY, WAYPORT_MASK_IDLE_INHIBIT,
              WAYPORT_MASK_LEGACY_WAYPIPE_PROTOCOLS, WAYPORT_CONTROL_PORT,
              WAYPORT_TRAY_PORT, WAYPORT_DEBUG, WAYPORT_CONFIG)
       │ overrides
3. Matching [targets.<name>] profile (selected via -t <name> / WAYPORT_TARGET=<name>)
       │ overrides
4. [defaults] table in config.toml
       │ overrides
5. Built-in defaults in wayport.constants
```

`config.toml` models (`DefaultsConfig`, `TargetProfileConfig`, `FileConfig`) are strict `msgspec.Struct` definitions with validation for ports (`1..65535`, distinct control/tray ports outside `[app_port_min, app_port_max]`), CID (`3 <= cid < VMADDR_CID_ANY`), compression, mimetypes policy, and `ssh_connect_timeout`. `RuntimeConfig` records explicit CLI flags (`compression_explicit`, `no_gpu_explicit`) and profile identity so `cli_target_args()` reproduces the exact configuration inside generated `.desktop` launchers and systemd units (`target_id` / `target_cache_key`).
