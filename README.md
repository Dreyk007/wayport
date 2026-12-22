# wayport

[![License: GPL v3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)
[![Platform: Linux | KVM](https://img.shields.io/badge/Platform-Linux%20%7C%20KVM-orange.svg)](#)
[![Desktop: KDE Plasma 6 Wayland](https://img.shields.io/badge/Desktop-KDE%20Plasma%206%20(Wayland)-informational.svg)](#)
[![Release: v0.3.0](https://img.shields.io/badge/Release-v0.3.0-success.svg)](#)

**Seamless KVM Guest & Remote Linux Application Integration for KDE Plasma 6 (Wayland) over `vhost-vsock`, Pure SSH, or Hybrid Transport.**

`wayport` brings `distrobox-export` and Qubes-like seamless window integration to KVM virtual machines and remote Linux hosts. It exports GUI applications directly into your host KDE Plasma 6 launcher (**KRunner** / **Kickoff**), rendering each remote window as an independent native Wayland surface on the host with full **System Tray (`StatusNotifierItem` + `DbusMenu`)**, **Desktop Notifications**, **KWallet 6**, and **KDE File Dialog (`KFileWidget`)** integration.

> For a deep dive into the wire protocols, Wayland stream masking, portal routing, and security model, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## Single Self-Deploying Binary (`wayport v0.3.0`)

`wayport v0.3.0` is packaged as a **single self-contained Nuitka `--mode=onefile` ELF binary** with **zero system Python dependencies**:

* **No `python3-dbus`, no `python3-gi`, no `gir1.2-gdkpixbuf-2.0`** are required on the host or inside the guest VM. The entire runtime (`msgspec`, `dbus-fast`, `Pillow`) is compiled into the binary.
* The **only required runtime dependency** on the host and in the guest/remote machine is **`waypipe`** (plus optional guest packages `xdg-desktop-portal-kde` and `kwallet6` for host-side KDE file dialogs and KWallet 6 integration).
* **Self-deploy:** `wayport install-guest` copies the **outer single-file ELF binary itself** (`sys.argv[0]`, resolved via `resolve_compiled_binary_path()`) into the guest and atomically replaces `~/.local/bin/wayport`. The same binary runs on the host, inside the guest control daemon, the guest wrapper, and the tray agent.
* **Deterministic builds:** `scripts/build_binary.py` injects `_EMBEDDED_BUILD_ID` into a staged copy of `src/wayport` (never dirtying `src/`), compiles the onefile ELF, and runs post-build smoke tests. `wayport --version` prints `wayport 0.3.0 (build <id>)`; the host automatically re-deploys the guest binary whenever its `build_id` or arch mismatches.

---

## Why `wayport`?

| Solution | Multi-Monitor Fractional Scaling | Chromium / Electron Quirks | System Tray & Notifications | Transport Flexibility |
| :--- | :--- | :--- | :--- | :--- |
| **SPICE (`virt-manager`)** | Broken (single framebuffer DPI, blurry scaling) | N/A (full desktop) | Trapped inside VM | Local KVM only |
| **Xpra / FreeRDP** | Blurry or laggy geometry recalculation on mixed-DPI | Often breaks CSD / Ozone | Partial | High overhead (video encoding) |
| **wprs** | Partial protocol coverage | Breaks across distro Rust/rkyv versions | None | Medium (CPU compression) |
| **Raw `waypipe ssh`** | Native (via Host KWin) | Loses KWallet, opens file dialogs in VM, blocks host sleep | None | SSH only, stalls on `ControlMaster` & `dmabuf` |
| **`wayport`** | **100% Native** (per-window `wp_fractional_scale_v1`) | **Full support** (Ozone Wayland, KWallet 6, native KDE file dialogs, safe singleton takeover) | **Full Bridge** (`StatusNotifierItem`, `DbusMenu`, `libnotify`) | **3 Modes:** `hybrid`, `vsock` (zero SSH), `ssh` (zero KVM/VSOCK) |

---

## Transport Modes

Choose the transport mode via `--mode` (`-m`), `WAYPORT_MODE`, a `[targets.<name>]` profile, or `[defaults].mode` in `~/.config/wayport/config.toml`:

| Mode | Control Plane | Data Plane (Wayland + Tray) | Typical Control Latency | Best For |
| :--- | :--- | :--- | :--- | :--- |
| **`hybrid`** *(default)* | SSH (`BatchMode=yes` + `ControlMaster`) | Native kernel `AF_VSOCK` (`vhost-vsock`) | ~0.4 s | Everyday KVM VMs with SSH: zero guest daemon setup, automatic self-deploy, and zero TCP/IP graphics overhead |
| **`vsock`** *(alias: `socket`)* | `AF_VSOCK` JSON-RPC (`:5000`) | Native kernel `AF_VSOCK` | **~0.1 s (4× faster)** | Air-gapped / networkless KVM VMs without `sshd` or virtual NIC, and lowest possible launch latency |
| **`ssh`** | SSH (`BatchMode=yes` + `ControlMaster`) | `ssh -R` Unix-socket tunnel + SSH `stdio` | ~0.4 s | Remote Linux PCs, workstations, servers over LAN / WireGuard / Tailscale / WAN, containers, or VMs without Virtio VSOCK |

### Choosing Between `hybrid`, `vsock`, and `ssh`

* **Why both `hybrid` and `vsock` exist:** In both modes, **100% of graphics (Wayland) and System Tray / Notifications flow over kernel `AF_VSOCK`** — even on older LTS hosts (such as Ubuntu 24.04 with C `waypipe 0.8.x`, which lacks a native `--vsock` flag), because `wayport` opens the host `AF_VSOCK` socket directly in Python and bridges it to the host `waypipe client` in memory.
  * Choose **`hybrid`** when you want **zero guest daemon setup** — just configure SSH keys (`ssh-copy-id`) and `wayport` automatically self-deploys the guest binary and works with dynamic VSOCK CIDs (`<cid auto="yes"/>`).
  * Choose **`vsock`** when you want **zero SSH dependency at runtime** (even removing `sshd` or the VM's NIC completely) and **4× faster command latency** — requires running `wayport install-guest` once and pinning a fixed CID (`<cid auto="no" address="3"/>`) in libvirt XML.
* Choose **`ssh`** whenever Virtio VSOCK is unavailable — e.g., **physical remote Linux PCs, workstations over LAN/VPN/WAN, cloud VMs, or containers**. Uses `lz4` compression by default (or `--compression zstd` on slow WAN links).

---

## Key Features

* **Three First-Class Transport Modes (`hybrid`, `vsock`/`socket`, `ssh`):** Seamlessly switch between kernel `AF_VSOCK`, pure SSH tunneling, or hybrid mode without changing your workflow.
* **True Per-Monitor Fractional Scaling:** Each application window is forwarded as an independent `wl_surface` to the host KWin compositor for crisp scaling across mixed-DPI monitors.
* **Cross-Version `waypipe` Bridge:** Transparently bridges older host `waypipe` versions (e.g., C `waypipe 0.8.x` on Ubuntu 24.04) with newer guest versions (e.g., Rust `waypipe 0.10+/0.11+` on Debian Testing/Arch), including pure `vsock` mode.
* **Automatic Electron / Chromium Support:** Auto-detects Electron/Chromium apps inside the guest (`resources/app.asar`, `icudtl.dat`, `chrome_crashpad_handler`) to inject `--ozone-platform=wayland` and `--password-store=kwallet6`, and includes a built-in `wl_shm` `ready-to-show` workaround (`ELECTRON_SHM_NUDGE_APPS`) so newer Electron apps like Qoder render at full native frame rates without slow DMABUF readbacks, plus a bare re-activation handoff when re-launching an already-running instance without CLI arguments.
* **`asyncio` + `dbus-fast` + `Pillow` Tray & Notification Bridge:** Mirrors guest tray icons (Chrome, Claude Desktop, Antigravity, VS Code, Telegram, etc.) and context menus into the host KDE Plasma 6 panel with rasterized ARGB32 pixmaps, plus an embedded `org.kde.StatusNotifierWatcher` for **100% headless VMs** and fast `<0.1ms` `org.freedesktop.Notifications` / `org.freedesktop.ScreenSaver` responders.
* **Kernel `peer_cid` Authentication:** Every `AF_VSOCK` listener (guest control daemon, host tray bridge, host runner bridge) verifies the kernel-provided peer CID before accepting data.
* **Host Sleep Protection:** Masks `zwp_idle_inhibit_manager_v1` (and, for legacy host `waypipe < 0.10`, newer 0.10+ Wayland globals) across chunk boundaries on uncompressed Wayland streams so background Electron apps never block laptop sleep.
* **Native KDE Plasma 6 File Dialogs on the Host:** Dynamically routes `plasma-xdg-desktop-portal-kde.service` (using lock-protected multi-session leases with zero-churn joins, synchronous restarts, and D-Bus `FileChooser` readiness polling) to the active `waypipe` socket so Open/Save dialogs appear on the host monitor, while propagating a Wayland/KDE activation environment to D-Bus-spawned KWallet/KDED services.
* **Per-VM Isolation & Deterministic Teardown:** Per-VM `systemd --user` tray services (`wayport-tray-<vm>.service`) with automatic port-conflict protection, a Python guest wrapper with `PR_SET_CHILD_SUBREAPER` and GUI-only `/proc` singleton takeover, full process-group teardown, and menu-gated tray-quit cleanup.
* **XDG `config.toml` with Named VM Profiles:** All settings live in `~/.config/wayport/config.toml` with `[defaults]` and named `[targets.<name>]` profiles (`wayport -t work-vm list`).
* **`--mimetypes` Export Policies:** Safe by default (`none`), with opt-in `custom-schemes`, `schemes`, and `all` policies for OAuth/deep-link callbacks.

---

## Prerequisites

### 1. Install Packages

**On the Host (Ubuntu / TuxedoOS / Debian / Arch / Fedora equivalents):**
```bash
sudo apt update && sudo apt install -y waypipe
# Only for hybrid/ssh modes:
sudo apt install -y openssh-client
```
No `python3-dbus`, `python3-gi`, or `gir1.2-gdkpixbuf-2.0` packages are needed.

**Inside the Guest VM / Remote Linux Host:**
```bash
sudo apt update && sudo apt install -y waypipe \
    xdg-desktop-portal xdg-desktop-portal-kde kwallet6 dbus-x11
```
`xdg-desktop-portal-kde` and `kwallet6` are optional (needed for host-side KDE file dialogs and KWallet 6 integration); `wayport` itself requires only `waypipe`.

### 2. Mode-Specific Setup

#### For `hybrid` and `vsock` modes (KVM `vhost-vsock` + VirGL)
1. **Load `vhost_vsock` on the host:**
   ```bash
   sudo modprobe vhost_vsock
   echo "vhost_vsock" | sudo tee /etc/modules-load.d/vhost-vsock.conf
   ```
   Ensure your user can access `/dev/vhost-vsock` (usually via the `kvm` group: `sudo usermod -aG kvm "$USER"` and re-login).
2. **Attach Virtio VSOCK (and optional Virtio 3D) in `virt-manager` XML (`<devices>`):**
   In `virt-manager`, enable XML editing (`Edit → Preferences → Enable XML editing`), shut down the VM, open its **Overview → XML** tab (or run `virsh edit <vm-name>`), and add inside `<devices>`:
   ```xml
   <video>
     <model type="virtio" heads="1" primary="yes">
       <acceleration accel3d="yes"/>
     </model>
   </video>
   <vsock model="virtio">
     <cid auto="no" address="3"/>
   </vsock>
   ```
   > **About `<cid>`:** A VSOCK **CID (Context ID)** is the VM's numeric address on `AF_VSOCK` (`0` = hypervisor, `1` = local loopback, `2` = host, `3+` = guest VMs). With `auto="yes"`, libvirt assigns the next free number on each boot (which works fine for `hybrid` mode, since the host listens on `CID_ANY` and the guest reports its local CID). For pure **`vsock` mode**, pinning `<cid auto="no" address="3"/>` (and `4`, `5`, … for additional VMs) guarantees that exported `.desktop` launchers with `--cid 3` always reach the exact same VM across reboots.
3. **Headless GPU permissions inside the VM (optional if disabling `sddm`):**
   ```bash
   sudo usermod -aG render,video "$USER" && sudo loginctl enable-linger "$USER"
   # Optional: disable guest display manager to save RAM
   sudo systemctl disable --now sddm
   ```

#### For `hybrid` and `ssh` modes (SSH access)
1. Configure passwordless SSH key authentication:
   ```bash
   ssh-copy-id user@linux-vm.local
   ```
2. For **`ssh` mode**, ensure the remote `sshd_config` allows Unix socket forwarding (enabled by default on Debian/Ubuntu):
   ```text
   AllowStreamLocalForwarding yes
   ```

#### For `vsock` (pure socket, zero-SSH) mode
Install and enable the guest control daemon (`wayport-guest.service`, listening on `AF_VSOCK` port `5000` for Host CID `2` only):
* **One-time bootstrap over SSH from the host** (after which `sshd` can even be stopped/removed):
  ```bash
  wayport -t user@linux-vm.local install-guest
  ```
* **Or locally inside an air-gapped VM (no SSH at all):**
  ```bash
  ./install.sh --guest
  # or: ./wayport install-guest --local
  ```
> **Note:** `install-guest` self-deploys the single-file `wayport` ELF binary to the guest and also attempts to enable systemd lingering (`loginctl enable-linger "$USER"`) so `wayport-guest.service` starts automatically on VM boot even when no user is logged in (if your distro restricts non-root `loginctl`, run `sudo loginctl enable-linger "$USER"` inside the VM once). Future host invocations automatically re-deploy the binary whenever its embedded `build_id` changes.

---

## Installation

### Option A — Prebuilt Release Binary (Recommended)

Download the release tarball (or raw binary) for Linux `x86_64` from GitHub Releases:

```bash
# Example: wayport-v0.3.0-linux-x86_64.tar.gz contains wayport, install.sh, LICENSE, README.md
mkdir wayport-release && tar -xzf wayport-v0.3.0-linux-x86_64.tar.gz -C wayport-release
cd wayport-release
./install.sh                # installs the ELF binary atomically to ~/.local/bin/wayport
```

Or install a specific prebuilt ELF binary from the source checkout:
```bash
./install.sh --binary /path/to/wayport-linux-x86_64
```

Inside a guest VM, `./install.sh --guest` installs the binary and runs `wayport install-guest --local` in one step.

To completely remove `wayport` (binary, systemd units, exported `.desktop` launchers, icons, managed venv, Nuitka onefile cache, portal hooks, `wayland-host` symlink, guest portal activation environment when set to `WAYLAND_DISPLAY=wayland-host`, and runtime sockets, while preserving `~/.config/wayport/config.toml`):
```bash
./install.sh --uninstall
```

### Option B — Source Checkout

Requires Python 3.10+; `nuitka` and `patchelf` are installed via the `dev` extra.

```bash
git clone https://github.com/Dreyk007/wayport.git
cd wayport
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

# Run directly from the repo checkout (launcher inserts ./src on sys.path):
./wayport --version

# Or compile the standalone single-file ELF binary and install it:
.venv/bin/python3 scripts/build_binary.py     # builds ./dist/wayport + smoke tests
./install.sh                                  # installs ./dist/wayport atomically
```

If no prebuilt ELF binary is present, `./install.sh` falls back to source mode: it uses the checkout's `.venv/bin/wayport` or creates an isolated user venv at `$XDG_DATA_HOME/wayport/venv` and writes a POSIX `sh` launcher to `~/.local/bin/wayport`.

Verify your environment with the built-in diagnostic command:
```bash
wayport doctor --mode hybrid -t user@linux-vm.local
wayport doctor --mode vsock  --cid 3
wayport doctor --mode ssh    -t user@workstation.lan
```

---

## Configuration (`~/.config/wayport/config.toml`)

Configuration lives in `$XDG_CONFIG_HOME/wayport/config.toml` (default `~/.config/wayport/config.toml`). Manage it with built-in commands:

```bash
wayport config init            # write a documented default config.toml (--force to overwrite)
wayport config show            # show the resolved runtime configuration
wayport config show --json     # machine-readable JSON
wayport config path            # print the resolved config.toml path
```

You can also point to another file with `--config PATH` or `WAYPORT_CONFIG=/path/to/config.toml`.

### `[defaults]` and Named `[targets.<name>]` Profiles

```toml
[defaults]
mode = "hybrid"              # hybrid | vsock | ssh
compression_vsock = "none"   # none | lz4 | zstd
compression_ssh = "lz4"
mimetypes = "none"           # none | custom-schemes | schemes | all
guest_bin_dir = "~/.local/bin"
badge_format = "{name} [{vm}]"
auto_start_tray = true

[targets.work-vm]
target = "alice@work-vm.local"
mode = "hybrid"
cid = 3
label = "Work VM"

[targets.lab]
mode = "vsock"
cid = 4
label = "Lab"

[targets.remote-pc]
target = "bob@workstation.lan"
mode = "ssh"
compression = "zstd"
vulkan_use_lvp = false
```

Activate a profile with `-t`/`--target` (or `WAYPORT_TARGET`):
```bash
wayport -t work-vm list
wayport -t lab export google-chrome
wayport -t remote-pc doctor
```

Precedence (highest to lowest): **CLI flags** → **`WAYPORT_*` environment variables** → **matching `[targets.<name>]` profile** → **`[defaults]`** → **built-in defaults**.

### `--mimetypes` Export Policies

`wayport export --mimetypes <policy>` controls the `MimeType=` entries written into exported host `.desktop` launchers (default `none`):

| Policy | Behavior | When to use |
| :--- | :--- | :--- |
| `none` *(default)* | Strips `MimeType=` entirely | Prevents guest file managers/browsers from hijacking local host folders/files when exported alongside native host apps |
| `custom-schemes` | Keeps only non-standard `x-scheme-handler/*` tokens (e.g. `slack://`, `tg://`, `vscode://`) | OAuth / deep-link callbacks from guest apps without taking over `http://`, `https://`, `mailto:`, or file types |
| `schemes` | Keeps all `x-scheme-handler/*` tokens (including `http`, `https`, `mailto`) | Make guest apps the default handler for web/URL schemes |
| `all` | Keeps every `MimeType=` token unchanged | Full guest default-app takeover |

```bash
wayport -t work-vm export --mimetypes custom-schemes slack telegram-desktop code
```

### CLI Flags & Environment Variables

| Environment Variable | CLI Flag | Default | Description |
| :--- | :--- | :--- | :--- |
| `WAYPORT_CONFIG` | `--config PATH` | `~/.config/wayport/config.toml` | Path to `config.toml` (overrides the XDG default) |
| `WAYPORT_MODE` | `-m, --mode` | `hybrid` | Transport mode: `hybrid`, `vsock` (`socket`), `ssh` |
| `WAYPORT_TARGET` | `-t, --target` | `""` | SSH target (`user@host`), profile name, label, or `vsock://<CID>` |
| `WAYPORT_CID` | `--cid` | `None` | Guest `AF_VSOCK` CID (`>= 3`) for `vsock` mode |
| `WAYPORT_COMPRESSION` | `-c, --compression` | `none` (`vsock`/`hybrid`), `lz4` (`ssh`) | `waypipe` compression (`none`, `lz4`, `zstd`) |
| `WAYPORT_NO_GPU` | `--no-gpu` / `--gpu` | `true` | Disable DMABUF forwarding in `waypipe` |
| `WAYPORT_MIMETYPES` | `--mimetypes` | `none` | Export MIME policy: `none`, `custom-schemes`, `schemes`, `all` |
| `WAYPORT_MASK_IDLE_INHIBIT` | *(config)* | `true` | Mask `zwp_idle_inhibit_manager_v1` when uncompressed |
| `WAYPORT_MASK_LEGACY_WAYPIPE_PROTOCOLS` | *(config)* | `true` | Auto-mask incompatible 0.10+ Wayland globals on host `waypipe < 0.10` when uncompressed |
| `WAYPORT_CONTROL_PORT` | `--control-port` | `5000` | Guest `AF_VSOCK` control RPC port |
| `WAYPORT_TRAY_PORT` | `--tray-port` | `5001` | Host `AF_VSOCK` tray bridge port |
| `WAYPORT_AUTO_START_TRAY` | `--no-tray` | `true` | Auto-start/touch the host systemd tray service during `run` |
| `WAYPORT_DEBUG` | `--debug` | `false` | Enable verbose bridge/session diagnostic logging |

---

## Usage

### Mode 1: `hybrid` (Default — SSH Control + VSOCK Data)
```bash
# List available GUI apps
wayport -t user@linux-vm.local list

# Export apps to KDE Plasma KRunner / Kickoff
wayport -t user@linux-vm.local export google-chrome org.kde.dolphin
wayport -t user@linux-vm.local export --mimetypes custom-schemes slack code

# Run an application directly from terminal
wayport -t user@linux-vm.local run google-chrome --incognito

# Remove exported apps (or everything for this target)
wayport -t user@linux-vm.local remove google-chrome
wayport -t user@linux-vm.local remove --all
```

### Mode 2: `vsock` / `socket` (Pure `AF_VSOCK` — Zero SSH)
```bash
# List apps directly over AF_VSOCK (CID 3)
wayport --mode vsock --cid 3 list
# Equivalent alias & URI shorthand:
wayport --mode socket -t vsock://3 list

# Export with a custom human-readable badge label
wayport --mode vsock --cid 3 -t dev-vm export google-chrome code

# Run directly over AF_VSOCK
wayport --mode vsock --cid 3 run org.kde.dolphin
```

### Mode 3: `ssh` (Pure SSH — Remote Linux PCs, Workstations, VPN & WAN)

Run GUI applications seamlessly from **any remote Linux machine** over LAN, WireGuard/Tailscale VPN, or the Internet — no KVM, `virt-manager`, or `vhost-vsock` required. Wayland windows stream over an `ssh -R` Unix-socket `waypipe` tunnel, while System Tray icons, `DbusMenu` context menus, and desktop notifications stream over SSH `stdio` (`wayport guest tray-agent --stdio`) with no extra open ports.

```bash
# 1. Verify connectivity and remote packages
wayport doctor --mode ssh -t user@workstation.lan

# 2. List available GUI applications on the remote machine
wayport --mode ssh -t user@workstation.lan list

# 3. Export apps into your local KDE Plasma launcher (KRunner / Kickoff)
#    and start the per-target SSH stdio tray & notification bridge
wayport --mode ssh -t user@workstation.lan export org.kde.kate code firefox

# 4. Run an application directly from terminal
#    - LAN / WireGuard / Tailscale: uses `lz4` compression by default
wayport --mode ssh -t user@workstation.lan run firefox
#    - Slow WAN / mobile internet: switch to `zstd` for lower bandwidth usage
wayport --mode ssh -t user@remote-pc.example.com -c zstd run firefox
#    - Fast gigabit LAN: optional `-c none` enables Wayland wire idle-inhibit masking
wayport --mode ssh -t user@workstation.lan -c none run firefox

# 5. Remove exported apps (and stop the SSH tray service with --all)
wayport --mode ssh -t user@workstation.lan remove firefox
wayport --mode ssh -t user@workstation.lan remove --all
```

> **Tips for remote Linux PCs & SSH config:**
> * **`~/.ssh/config` aliases work directly:** If you define a `Host work-pc` entry in `~/.ssh/config` (custom port, `ProxyJump`, IdentityFile), you can pass `-t work-pc` directly.
> * **Physical GPU on the remote PC:** Set `vulkan_use_lvp = false` in the profile/config if you want Vulkan apps on the remote machine to use its hardware GPU ICD instead of software Lavapipe.
> * **Shared physical desktop:** If someone else is actively using the same Linux account on the remote PC's physical monitor at the same time, set `enable_singleton_takeover = false` and `enable_portal_routing = false` so your remote session does not close their local browser/IDE or redirect their file dialogs.

### Monitor System Tray & Notification Bridge Logs
```bash
# Per-target systemd user service
journalctl --user -u 'wayport-tray-*.service' -f
```

---

## Troubleshooting

* **`/dev/vhost-vsock` missing or inaccessible on host:** Run `sudo modprobe vhost_vsock`; for permission errors add your user to the `kvm` group (`sudo usermod -aG kvm "$USER"`), or use `--mode ssh` if VSOCK is unavailable.
* **`Cannot connect to guest AF_VSOCK CID ... port 5000`:** Ensure the guest has a Virtio VSOCK device with matching CID, `wayport-guest.service` is active (`systemctl --user status wayport-guest.service`), and systemd lingering is enabled (`sudo loginctl enable-linger "$USER"`). Re-install via `wayport install-guest`.
* **`Guest VSOCK CID: /dev/vsock missing inside guest VM` (doctor):** Attach a Virtio VSOCK device to the VM in libvirt/virt-manager.
* **Legacy guest `waypipe 0.8.x` in `hybrid` mode:** `wayport doctor` flags guests whose `waypipe` lacks `--vsock` / is `< 0.10`; upgrade the guest `waypipe` to Rust `>= 0.10` or use `--mode ssh`.
* **`ssh` mode exits immediately with forwarding error:** Check that `/etc/ssh/sshd_config` on the remote host allows `AllowStreamLocalForwarding yes`.
* **Tray icons do not appear:** Run `wayport doctor` to confirm the bundled runtime libraries and transport health, then inspect `journalctl --user -u 'wayport-tray-*.service' -f`.
* **Using multiple VMs simultaneously in `hybrid`/`vsock` mode:** Pass a unique `--tray-port` (e.g. `5002`) for the second VM so each host tray daemon binds its own `AF_VSOCK` port.

---

## Contributing & Testing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the `src/wayport/` layout, development setup, and release build instructions:

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check src/ tests/ scripts/
.venv/bin/mypy src/wayport scripts/build_binary.py
.venv/bin/pytest -v tests/
shellcheck install.sh
.venv/bin/python3 scripts/build_binary.py
```

---

## License

This project is licensed under the **GNU General Public License v3.0 or later** — see the [LICENSE](LICENSE) file for details.
