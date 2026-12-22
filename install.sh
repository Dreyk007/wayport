#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Installer for wayport v0.3.0+ (prebuilt single-file ELF binary or source checkout).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
XDG_DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
XDG_CACHE_HOME="${XDG_CACHE_HOME:-${HOME}/.cache}"
INSTALL_DIR="${WAYPORT_INSTALL_DIR:-${HOME}/.local/bin}"
SCRIPT_NAME="wayport"
ACTION="host"
BINARY_PATH=""

usage() {
    cat <<EOF
Usage: $(basename "$0") [OPTIONS]

Options:
  --host             Install host CLI into ${INSTALL_DIR} (default)
  --guest            Install inside a guest VM and enable wayport-guest.service (pure VSOCK mode)
  --uninstall        Remove wayport binaries, systemd units, exported launchers, icons, portal hooks, and cache
  --binary <PATH>    Install a specific prebuilt ELF binary (e.g. wayport-linux-x86_64)
  -h, --help         Show this help message
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --host)
            ACTION="host"
            shift
            ;;
        --guest)
            ACTION="guest"
            shift
            ;;
        --uninstall)
            ACTION="uninstall"
            shift
            ;;
        --binary)
            if [ "$#" -lt 2 ]; then
                echo "[ERROR] --binary requires a path argument." >&2
                usage >&2
                exit 1
            fi
            BINARY_PATH="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "[ERROR] Unknown option: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

is_elf_binary() {
    local path="$1"
    [ -f "$path" ] || return 1
    local magic
    magic="$(od -An -tx1 -N4 "$path" 2>/dev/null | tr -d ' \n')"
    [ "$magic" = "7f454c46" ]
}

install_binary_atomic() {
    local src="$1"
    mkdir -p "${INSTALL_DIR}"
    local tmp="${INSTALL_DIR}/.wayport.tmp.$$"
    install -m 0755 "$src" "$tmp"
    mv -f "$tmp" "${INSTALL_DIR}/${SCRIPT_NAME}"
    rm -rf "${INSTALL_DIR}/.wayport-src"
}

write_source_launcher() {
    local target_bin="$1"
    mkdir -p "${INSTALL_DIR}"
    local tmp="${INSTALL_DIR}/.wayport.tmp.$$"
    printf '#!/bin/sh\nexec "%s" "$@"\n' "$target_bin" > "$tmp"
    chmod 0755 "$tmp"
    mv -f "$tmp" "${INSTALL_DIR}/${SCRIPT_NAME}"
    rm -rf "${INSTALL_DIR}/.wayport-src"
}

if [ "$ACTION" = "uninstall" ]; then
    echo "[*] Uninstalling ${SCRIPT_NAME} and cleaning up generated files..."

    SYSTEMD_USER_DIR="${XDG_CONFIG_HOME}/systemd/user"
    HAD_UNITS=0
    HAD_GUEST_UNIT=0
    for unit_path in "${SYSTEMD_USER_DIR}"/wayport-tray-*.service "${SYSTEMD_USER_DIR}/wayport-guest.service"; do
        [ -e "$unit_path" ] || continue
        unit_name="$(basename "$unit_path")"
        if [ "$unit_name" = "wayport-guest.service" ]; then
            HAD_GUEST_UNIT=1
        fi
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user disable --now "$unit_name" >/dev/null 2>&1 || true
        fi
        rm -f "$unit_path"
        echo "[OK] Removed systemd unit: ${unit_name}"
        HAD_UNITS=1
    done
    if [ "$HAD_UNITS" -eq 1 ] && command -v systemctl >/dev/null 2>&1; then
        systemctl --user daemon-reload >/dev/null 2>&1 || true
        systemctl --user reset-failed >/dev/null 2>&1 || true
    fi

    for bin_name in "${SCRIPT_NAME}" .wayport-src wayport-wrapper wayport-tray-agent wayport-daemon; do
        target="${INSTALL_DIR}/${bin_name}"
        if [ -e "$target" ] || [ -L "$target" ]; then
            rm -rf "$target"
            echo "[OK] Removed ${target}"
        fi
    done

    VENV_DATA_DIR="${XDG_DATA_HOME}/wayport"
    if [ -d "$VENV_DATA_DIR" ]; then
        rm -rf "$VENV_DATA_DIR"
        echo "[OK] Removed ${VENV_DATA_DIR}"
    fi

    ICONS_DIR="${XDG_DATA_HOME}/icons/wayport"
    if [ -d "$ICONS_DIR" ]; then
        rm -rf "$ICONS_DIR"
        echo "[OK] Removed ${ICONS_DIR}"
    fi

    CACHE_DIR="${XDG_CACHE_HOME}/wayport"
    if [ -d "$CACHE_DIR" ]; then
        rm -rf "$CACHE_DIR"
        echo "[OK] Removed ${CACHE_DIR}"
    fi

    APPS_DIR="${XDG_DATA_HOME}/applications"
    REMOVED_DESKTOPS=0
    for desktop_file in "${APPS_DIR}"/wayport-*.desktop; do
        [ -e "$desktop_file" ] || continue
        rm -f "$desktop_file"
        REMOVED_DESKTOPS=$((REMOVED_DESKTOPS + 1))
    done
    if [ "$REMOVED_DESKTOPS" -gt 0 ]; then
        echo "[OK] Removed ${REMOVED_DESKTOPS} exported .desktop launcher(s) from ${APPS_DIR}"
    fi

    PORTAL_DIR="${XDG_CONFIG_HOME}/xdg-desktop-portal"
    if [ -f "${PORTAL_DIR}/portals.conf.wayport-bak" ]; then
        mv -f "${PORTAL_DIR}/portals.conf.wayport-bak" "${PORTAL_DIR}/portals.conf"
        echo "[OK] Restored ${PORTAL_DIR}/portals.conf from wayport backup"
    elif [ -f "${PORTAL_DIR}/portals.conf" ] && grep -q "Managed by wayport" "${PORTAL_DIR}/portals.conf" 2>/dev/null; then
        rm -f "${PORTAL_DIR}/portals.conf"
        echo "[OK] Removed wayport-generated ${PORTAL_DIR}/portals.conf"
    fi

    PORTAL_DROPIN_REMOVED=0
    for PORTAL_DROPIN_DIR in \
        "${XDG_CONFIG_HOME}/systemd/user/xdg-desktop-portal.service.d" \
        "${XDG_CONFIG_HOME}/systemd/user/plasma-xdg-desktop-portal-kde.service.d"; do
        if [ -f "${PORTAL_DROPIN_DIR}/wayport.conf" ]; then
            rm -f "${PORTAL_DROPIN_DIR}/wayport.conf"
            echo "[OK] Removed ${PORTAL_DROPIN_DIR}/wayport.conf"
            PORTAL_DROPIN_REMOVED=1
        fi
        if [ -d "${PORTAL_DROPIN_DIR}" ]; then
            rmdir "${PORTAL_DROPIN_DIR}" 2>/dev/null || true
        fi
    done
    if [ "$PORTAL_DROPIN_REMOVED" -eq 1 ] && command -v systemctl >/dev/null 2>&1; then
        systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi

    RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    if [ -L "${RUNTIME_DIR}/wayland-host" ]; then
        rm -f "${RUNTIME_DIR}/wayland-host"
        echo "[OK] Removed ${RUNTIME_DIR}/wayland-host"
    fi
    if command -v systemctl >/dev/null 2>&1 && \
       systemctl --user show-environment 2>/dev/null | grep -qx 'WAYLAND_DISPLAY=wayland-host'; then
        if [ -S "${RUNTIME_DIR}/wayland-0" ] && [ ! -L "${RUNTIME_DIR}/wayland-0" ]; then
            systemctl --user unset-environment QT_WAYLAND_RECONNECT >/dev/null 2>&1 || true
            systemctl --user set-environment WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland >/dev/null 2>&1 || true
            if command -v dbus-update-activation-environment >/dev/null 2>&1; then
                dbus-update-activation-environment --systemd WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland >/dev/null 2>&1 || true
            fi
            systemctl --user try-restart plasma-xdg-desktop-portal-kde.service xdg-desktop-portal.service >/dev/null 2>&1 || true
        else
            systemctl --user unset-environment \
                WAYLAND_DISPLAY XDG_SESSION_TYPE QT_QPA_PLATFORM QT_QPA_PLATFORMTHEME \
                QT_WAYLAND_RECONNECT XDG_CURRENT_DESKTOP KDE_SESSION_VERSION >/dev/null 2>&1 || true
            if command -v dbus-update-activation-environment >/dev/null 2>&1; then
                dbus-update-activation-environment WAYLAND_DISPLAY= "QT_QPA_PLATFORM=wayland;offscreen" >/dev/null 2>&1 || true
            fi
            systemctl --user stop plasma-xdg-desktop-portal-kde.service xdg-desktop-portal.service >/dev/null 2>&1 || true
        fi
    fi
    if [ -d "${RUNTIME_DIR}/wayport" ]; then
        rm -rf "${RUNTIME_DIR}/wayport"
        echo "[OK] Removed ${RUNTIME_DIR}/wayport"
    fi
    for rt_file in "${RUNTIME_DIR}"/wayport-*; do
        if [ -e "$rt_file" ] || [ -L "$rt_file" ] || [ -S "$rt_file" ]; then
            rm -rf "$rt_file"
        fi
    done

    if [ "$REMOVED_DESKTOPS" -gt 0 ]; then
        if command -v update-desktop-database >/dev/null 2>&1; then
            update-desktop-database "$APPS_DIR" >/dev/null 2>&1 || true
        fi
        if command -v kbuildsycoca6 >/dev/null 2>&1; then
            kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
        fi
    fi

    if [ -f "${XDG_CONFIG_HOME}/wayport/config.toml" ]; then
        echo "[i] Preserved user configuration at ${XDG_CONFIG_HOME}/wayport/config.toml"
    fi

    if [ "$HAD_GUEST_UNIT" -eq 1 ]; then
        echo "[i] Note: systemd user linger was left unchanged. To disable it: loginctl disable-linger \"\$USER\""
    fi

    echo "[DONE] ${SCRIPT_NAME} uninstall complete."
    exit 0
fi

if [ -n "$BINARY_PATH" ]; then
    if [ ! -f "$BINARY_PATH" ]; then
        echo "[ERROR] Binary not found: ${BINARY_PATH}" >&2
        exit 1
    fi
    if ! is_elf_binary "$BINARY_PATH"; then
        echo "[ERROR] Not a valid ELF binary: ${BINARY_PATH}" >&2
        exit 1
    fi
    echo "[*] Installing prebuilt binary ${BINARY_PATH} to ${INSTALL_DIR}/${SCRIPT_NAME}..."
    install_binary_atomic "$BINARY_PATH"
    INSTALL_KIND="prebuilt binary ${BINARY_PATH}"
elif is_elf_binary "${SCRIPT_DIR}/dist/wayport"; then
    echo "[*] Installing built ELF binary ${SCRIPT_DIR}/dist/wayport to ${INSTALL_DIR}/${SCRIPT_NAME}..."
    install_binary_atomic "${SCRIPT_DIR}/dist/wayport"
    INSTALL_KIND="dist/wayport ELF"
elif is_elf_binary "${SCRIPT_DIR}/${SCRIPT_NAME}"; then
    echo "[*] Installing release ELF binary ${SCRIPT_DIR}/${SCRIPT_NAME} to ${INSTALL_DIR}/${SCRIPT_NAME}..."
    install_binary_atomic "${SCRIPT_DIR}/${SCRIPT_NAME}"
    INSTALL_KIND="release ELF"
elif [ -f "${SCRIPT_DIR}/pyproject.toml" ] && [ -d "${SCRIPT_DIR}/src/wayport" ]; then
    if [ -x "${SCRIPT_DIR}/.venv/bin/wayport" ]; then
        VENV_WAYPORT="${SCRIPT_DIR}/.venv/bin/wayport"
    else
        VENV_DIR="${XDG_DATA_HOME}/wayport/venv"
        if [ ! -x "${VENV_DIR}/bin/python3" ] && [ ! -x "${VENV_DIR}/bin/python" ]; then
            echo "[*] Creating isolated virtualenv at ${VENV_DIR}..."
            mkdir -p "$(dirname "${VENV_DIR}")"
            python3 -m venv "${VENV_DIR}"
        fi
        echo "[*] Installing wayport from source into ${VENV_DIR}..."
        "${VENV_DIR}/bin/pip" install --quiet --upgrade "${SCRIPT_DIR}"
        VENV_WAYPORT="${VENV_DIR}/bin/wayport"
    fi
    echo "[*] Installing source launcher at ${INSTALL_DIR}/${SCRIPT_NAME} -> ${VENV_WAYPORT}..."
    write_source_launcher "$VENV_WAYPORT"
    INSTALL_KIND="source launcher (${VENV_WAYPORT})"
else
    echo "[ERROR] No prebuilt ELF binary or Python source checkout found in ${SCRIPT_DIR}." >&2
    exit 1
fi

if ! command -v waypipe >/dev/null 2>&1; then
    echo "[!] Warning: 'waypipe' is not installed. Install it via: sudo apt install waypipe"
fi

if [ "$ACTION" = "guest" ]; then
    if [ ! -e /dev/vsock ]; then
        echo "[!] Warning: /dev/vsock not found inside this VM. Attach a Virtio VSOCK device for pure vsock mode."
    fi
    "${INSTALL_DIR}/${SCRIPT_NAME}" install-guest --local
    echo "[OK] Guest setup complete."
    exit 0
fi

if [ ! -e /dev/vhost-vsock ]; then
    echo "[!] Note: /dev/vhost-vsock not found (needed for 'hybrid' and 'vsock' modes; not required for 'ssh' mode)."
    echo "          To enable VSOCK on the host: sudo modprobe vhost_vsock"
fi

if [[ ":${PATH}:" != *":${INSTALL_DIR}:"* ]]; then
    echo "[!] Note: ${INSTALL_DIR} is not currently in your PATH."
fi

echo "[OK] Installed ${INSTALL_DIR}/${SCRIPT_NAME} (${INSTALL_KIND})"
echo "     Run '${SCRIPT_NAME} doctor' or '${SCRIPT_NAME} --help' to get started."
