# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 2 batch exporter, exact remover, and host systemd unit tests."""

from __future__ import annotations

import base64
import io
import os
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from wayport import get_build_id
from wayport.config import HostPaths, RuntimeConfig, build_runtime_config, resolve_host_paths
from wayport.constants import TransportError
from wayport.desktop import (
    exported_desktop_filename,
    parse_desktop_metadata,
)
from wayport.host import exporter
from wayport.host import systemd as systemd_mod
from wayport.host.exporter import (
    export_applications,
    install_guest_components,
    list_guest_applications,
    remove_applications,
)
from wayport.host.systemd import (
    disable_and_remove_tray_service,
    enable_tray_service,
    ensure_tray_service_running,
    find_conflicting_active_tray_service,
    render_guest_daemon_service_unit,
    render_host_tray_service_unit,
)
from wayport.protocol import (
    AppEntry,
    ExportBundleResponse,
    ExportedAppItem,
    ExportedIconData,
    PingResponse,
    RunAppRequest,
)
from wayport.transport.base import StreamingSession, TransportBackend


def _cfg(tmp_path: Path, **kwargs: object) -> RuntimeConfig:
    mode = str(kwargs.get("mode", "hybrid"))
    default_require = bool(kwargs.get("vm_target")) or mode in ("hybrid", "ssh")
    require_target = bool(kwargs.pop("require_target", default_require))
    env = {"HOME": str(tmp_path / "home")}
    return build_runtime_config(env=env, require_target=require_target, **kwargs)  # type: ignore[arg-type]


def _paths(tmp_path: Path) -> HostPaths:
    home = tmp_path / "host-home"
    runtime = tmp_path / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    return resolve_host_paths(
        env={"HOME": str(home), "XDG_RUNTIME_DIR": str(runtime)},
        home=home,
        uid=1000,
    )


class FakeTransport(TransportBackend):
    def __init__(
        self,
        *,
        bundle: ExportBundleResponse | None = None,
        ping: PingResponse | None = None,
    ) -> None:
        self.bundle = bundle
        self.ping_response = ping or PingResponse(
            ok=True,
            build_id=get_build_id(),
            capabilities=["export_bundle"],
        )
        self.apps: list[AppEntry] = []
        self.export_bundle_calls: list[list[str]] = []
        self.get_desktop_calls: list[str] = []
        self.get_icon_calls: list[str] = []
        self.ensure_calls = 0
        self.install_calls: list[bool] = []

    def ping(self, *, ensure_deployed: bool = True) -> PingResponse:
        return self.ping_response

    def ensure_guest_ready(self) -> PingResponse:
        self.ensure_calls += 1
        return self.ping_response

    def resolve_expected_vsock_cid(self) -> int:
        return 3

    def remote_wayport_command(self) -> list[str]:
        return ["/usr/bin/wayport"]

    def list_apps(self) -> list[AppEntry]:
        return list(self.apps)

    def get_desktop(self, app_id: str) -> str:
        self.get_desktop_calls.append(app_id)
        raise TransportError("Desktop file not found")

    def get_icon(self, icon_name: str) -> tuple[str, bytes] | None:
        self.get_icon_calls.append(icon_name)
        return None

    def export_bundle(self, app_ids: Sequence[str]) -> ExportBundleResponse:
        self.export_bundle_calls.append(list(app_ids))
        if self.bundle is None:
            return ExportBundleResponse(ok=True)
        return self.bundle

    def start_app_session(self, req: RunAppRequest) -> StreamingSession:
        raise NotImplementedError

    def start_tray_session(
        self,
        *,
        vsock_port: int | None,
        stdio: bool = False,
        debug: bool = False,
    ) -> StreamingSession | subprocess.Popen[bytes]:
        raise NotImplementedError

    def install_guest_service(self, *, local: bool = False) -> None:
        self.install_calls.append(local)

    def check_health(self) -> tuple[bool, str]:
        return True, "fake ready"


@pytest.fixture(autouse=True)
def _no_host_side_effects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(exporter, "enable_tray_service", lambda cfg, *, paths=None: True)
    monkeypatch.setattr(exporter, "_refresh_host_desktop_cache", lambda apps_dir: None)
    monkeypatch.setattr(exporter.shutil, "which", lambda name: None)


def _desktop_text(name: str, exe: str, icon: str, extra: str = "") -> str:
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={name}\n"
        f"Exec=/usr/bin/{exe} %U\n"
        f"Icon={icon}\n"
        f"{extra}"
    )


def test_export_applications_batch_rpc_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    items = [
        ExportedAppItem(
            app_id="firefox",
            desktop_content=_desktop_text("Firefox", "firefox", "firefox-icon"),
            icon_name="firefox-icon",
            icon=ExportedIconData(
                ext=".png",
                b64=base64.b64encode(b"PNGDATA").decode("ascii"),
            ),
        ),
        ExportedAppItem(
            app_id="kate",
            desktop_content="[Desktop Entry]\nType=Application\nName=Kate\nExec=/usr/bin/kate\n",
            icon_name="",
            icon=None,
        ),
        ExportedAppItem(
            app_id="dolphin",
            desktop_content="[Desktop Entry]\nType=Application\nName=Dolphin\n"
            "Exec=/usr/bin/dolphin\n",
            icon_name="dolphin-icon",
            icon=ExportedIconData(
                ext=".svg",
                b64=base64.b64encode(b"<svg/>").decode("ascii"),
            ),
        ),
    ]
    transport = FakeTransport(
        bundle=ExportBundleResponse(ok=True, items=items, missing=[])
    )
    rc = export_applications(
        cfg,
        ["firefox", "kate", "dolphin"],
        transport=transport,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc == 0
    assert transport.export_bundle_calls == [["firefox", "kate", "dolphin"]]
    assert transport.get_desktop_calls == []
    assert transport.get_icon_calls == []
    assert transport.ensure_calls == 1

    expected_files = sorted(
        exported_desktop_filename(cfg, app_id) for app_id in ("firefox", "kate", "dolphin")
    )
    assert sorted(p.name for p in paths.apps_dir.glob("*.desktop")) == expected_files

    ff_path = paths.apps_dir / exported_desktop_filename(cfg, "firefox")
    ff_text = ff_path.read_text(encoding="utf-8")
    assert f"X-Wayport-Target={cfg.target_id}" in ff_text
    assert f"X-Wayport-Cache-Key={cfg.target_cache_key}" in ff_text
    assert "X-Wayport-App-Id=firefox" in ff_text
    assert "Name=Firefox [box.lan]" in ff_text
    assert (
        "Exec=/usr/bin/wayport --mode hybrid --target alice@box.lan run -- "
        "/usr/bin/firefox %U"
    ) in ff_text
    assert os.stat(ff_path).st_mode & 0o777 == 0o644

    assert sorted(p.name for p in paths.icons_dir.iterdir()) == sorted([
        f"{cfg.target_cache_key}-firefox.png",
        f"{cfg.target_cache_key}-dolphin.svg",
    ])
    captured = capsys.readouterr()
    assert "[OK] Exported 'firefox'" in captured.out
    assert "[DONE] Desktop launcher cache updated." in captured.out


def test_export_missing_app_returns_one_and_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    bundle = ExportBundleResponse(
        ok=True,
        items=[
            ExportedAppItem(
                app_id="firefox",
                desktop_content=_desktop_text("Firefox", "firefox", "ff"),
                icon_name="ff",
                icon=None,
            )
        ],
        missing=["ghost"],
    )
    transport = FakeTransport(bundle=bundle)
    rc = export_applications(
        cfg,
        ["firefox", "ghost"],
        transport=transport,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc == 1
    assert "Application 'ghost' not found" in capsys.readouterr().err
    assert (paths.apps_dir / exported_desktop_filename(cfg, "firefox")).is_file()


def test_export_all_missing_returns_one(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    transport = FakeTransport(
        bundle=ExportBundleResponse(ok=True, items=[], missing=["ghost"])
    )
    rc = export_applications(
        cfg,
        ["ghost"],
        transport=transport,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc == 1


def test_export_fallback_without_export_bundle_capability(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")

    class LegacyTransport(FakeTransport):
        def get_desktop(self, app_id: str) -> str:
            self.get_desktop_calls.append(app_id)
            if app_id == "demo":
                return _desktop_text("Demo", "demo", "demo-icon")
            raise TransportError("Desktop file not found")

        def get_icon(self, icon_name: str) -> tuple[str, bytes] | None:
            self.get_icon_calls.append(icon_name)
            if icon_name == "demo-icon":
                return (".png", b"PNG")
            return None

    transport = LegacyTransport(
        ping=PingResponse(ok=True, build_id=get_build_id(), capabilities=[])
    )
    rc = export_applications(
        cfg,
        ["demo", "nope"],
        transport=transport,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc == 1
    assert transport.export_bundle_calls == []
    assert transport.get_desktop_calls == ["demo", "nope"]
    assert transport.get_icon_calls == ["demo-icon"]
    assert (paths.apps_dir / exported_desktop_filename(cfg, "demo")).is_file()
    assert (paths.icons_dir / f"{cfg.target_cache_key}-demo.png").is_file()


def test_export_rejects_unsafe_icon_but_still_exports_desktop(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    bundle = ExportBundleResponse(
        ok=True,
        items=[
            ExportedAppItem(
                app_id="evil-icon-app",
                desktop_content=_desktop_text("Evil", "evil", "evil-icon"),
                icon_name="evil-icon",
                icon=ExportedIconData(
                    ext=".exe",
                    b64=base64.b64encode(b"MZ").decode("ascii"),
                ),
            )
        ],
        missing=[],
    )
    transport = FakeTransport(bundle=bundle)
    rc = export_applications(
        cfg,
        ["evil-icon-app"],
        transport=transport,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc == 0
    desktop_path = paths.apps_dir / exported_desktop_filename(cfg, "evil-icon-app")
    assert desktop_path.is_file()
    assert not paths.icons_dir.exists() or not list(paths.icons_dir.iterdir())


def test_bug1_bug3_multi_target_export_and_exact_removal(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    targets = {
        "alice": _cfg(tmp_path, mode="hybrid", vm_target="alice@vm"),
        "bob": _cfg(tmp_path, mode="hybrid", vm_target="bob@vm"),
        "debian": _cfg(tmp_path, mode="hybrid", vm_target="user@debian"),
        "debian-testing": _cfg(tmp_path, mode="hybrid", vm_target="user@debian-testing"),
    }
    assert len({cfg.target_cache_key for cfg in targets.values()}) == 4

    for name, cfg in targets.items():
        bundle = ExportBundleResponse(
            ok=True,
            items=[
                ExportedAppItem(
                    app_id="firefox",
                    desktop_content=_desktop_text("Firefox", "firefox", "firefox-icon"),
                    icon_name="firefox-icon",
                    icon=ExportedIconData(
                        ext=".png",
                        b64=base64.b64encode(f"icon-{name}".encode()).decode("ascii"),
                    ),
                )
            ],
            missing=[],
        )
        transport = FakeTransport(bundle=bundle)
        rc = export_applications(
            cfg,
            ["firefox"],
            transport=transport,
            paths=paths,
            wayport_cmd=["/usr/bin/wayport"],
        )
        assert rc == 0

    desktop_files = sorted(p.name for p in paths.apps_dir.glob("*.desktop"))
    assert len(desktop_files) == 4
    assert len(set(desktop_files)) == 4
    icon_files = sorted(p.name for p in paths.icons_dir.iterdir())
    assert len(icon_files) == 4
    assert len(set(icon_files)) == 4

    # remove --all on debian must leave debian-testing untouched.
    assert remove_applications(targets["debian"], [], remove_all=True, paths=paths) == 0
    remaining = sorted(p.name for p in paths.apps_dir.glob("*.desktop"))
    assert exported_desktop_filename(targets["debian"], "firefox") not in remaining
    assert exported_desktop_filename(targets["debian-testing"], "firefox") in remaining
    assert len(remaining) == 3
    assert len(list(paths.icons_dir.iterdir())) == 3

    # remove --all on alice@vm must leave bob@vm untouched.
    assert remove_applications(targets["alice"], [], remove_all=True, paths=paths) == 0
    remaining = sorted(p.name for p in paths.apps_dir.glob("*.desktop"))
    assert exported_desktop_filename(targets["alice"], "firefox") not in remaining
    assert exported_desktop_filename(targets["bob"], "firefox") in remaining
    assert len(remaining) == 2
    assert len(list(paths.icons_dir.iterdir())) == 2

    # Single-app removal deletes its icon too (no orphan icons).
    testing_file = paths.apps_dir / exported_desktop_filename(targets["debian-testing"], "firefox")
    testing_meta = parse_desktop_metadata(testing_file.read_text(encoding="utf-8"))
    testing_icon = Path(testing_meta["Icon"])
    assert testing_icon.is_file()
    assert (
        remove_applications(
            targets["debian-testing"], ["firefox"], remove_all=False, paths=paths
        )
        == 0
    )
    assert not testing_file.exists()
    assert not testing_icon.exists()
    assert len(list(paths.icons_dir.iterdir())) == 1
    bob_file = paths.apps_dir / exported_desktop_filename(targets["bob"], "firefox")
    assert bob_file.is_file()
    bob_icon = Path(parse_desktop_metadata(bob_file.read_text(encoding="utf-8"))["Icon"])
    assert bob_icon.is_file()


def test_single_app_remove_deletes_only_orphan_icon(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    items = [
        ExportedAppItem(
            app_id="firefox",
            desktop_content=_desktop_text("Firefox", "firefox", "firefox-icon"),
            icon_name="firefox-icon",
            icon=ExportedIconData(
                ext=".png",
                b64=base64.b64encode(b"FF").decode("ascii"),
            ),
        ),
        ExportedAppItem(
            app_id="kate",
            desktop_content=_desktop_text("Kate", "kate", "kate-icon"),
            icon_name="kate-icon",
            icon=ExportedIconData(
                ext=".svg",
                b64=base64.b64encode(b"<svg/>").decode("ascii"),
            ),
        ),
    ]
    transport = FakeTransport(
        bundle=ExportBundleResponse(ok=True, items=items, missing=[])
    )
    assert (
        export_applications(
            cfg,
            ["firefox", "kate"],
            transport=transport,
            paths=paths,
            wayport_cmd=["/usr/bin/wayport"],
        )
        == 0
    )
    ff_icon = paths.icons_dir / f"{cfg.target_cache_key}-firefox.png"
    kate_icon = paths.icons_dir / f"{cfg.target_cache_key}-kate.svg"
    assert ff_icon.is_file()
    assert kate_icon.is_file()

    assert remove_applications(cfg, ["firefox"], remove_all=False, paths=paths) == 0
    assert not (paths.apps_dir / exported_desktop_filename(cfg, "firefox")).exists()
    assert (paths.apps_dir / exported_desktop_filename(cfg, "kate")).exists()
    assert not ff_icon.exists()
    assert kate_icon.is_file()


def test_legacy_v02_files_exact_match_without_prefix_collision(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.apps_dir.mkdir(parents=True, exist_ok=True)
    cfg_debian = _cfg(tmp_path, mode="hybrid", vm_target="user@debian")
    cfg_testing = _cfg(tmp_path, mode="hybrid", vm_target="user@debian-testing")

    legacy_debian = paths.apps_dir / "wayport-debian-firefox.desktop"
    legacy_testing = paths.apps_dir / "wayport-debian-testing-firefox.desktop"
    debian_body = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Firefox [debian]\n"
        "Exec=/usr/bin/wayport --mode hybrid --target user@debian run -- /usr/bin/firefox\n"
    )
    testing_body = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Firefox [debian-testing]\n"
        "Exec=/usr/bin/wayport --mode hybrid --target user@debian-testing run -- "
        "/usr/bin/firefox\n"
    )
    legacy_debian.write_text(debian_body, encoding="utf-8")
    legacy_testing.write_text(testing_body, encoding="utf-8")

    assert remove_applications(cfg_debian, ["firefox"], remove_all=False, paths=paths) == 0
    assert not legacy_debian.exists()
    assert legacy_testing.exists()

    legacy_debian.write_text(debian_body, encoding="utf-8")
    assert remove_applications(cfg_debian, [], remove_all=True, paths=paths) == 0
    assert not legacy_debian.exists()
    assert legacy_testing.exists()
    assert remove_applications(cfg_testing, [], remove_all=True, paths=paths) == 0
    assert not legacy_testing.exists()


def test_remove_all_keeps_shared_icon_referenced_by_other_desktop(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.apps_dir.mkdir(parents=True, exist_ok=True)
    paths.icons_dir.mkdir(parents=True, exist_ok=True)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    shared_icon = paths.icons_dir / "shared.png"
    shared_icon.write_bytes(b"PNG")
    foreign_icon = paths.icons_dir / "foreign.png"
    foreign_icon.write_bytes(b"PNG")
    (paths.apps_dir / "foreign.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Foreign\n"
        f"Exec=/usr/bin/other --mode hybrid --target other@vm run -- /usr/bin/x\n"
        f"Icon={shared_icon}\n",
        encoding="utf-8",
    )
    (paths.apps_dir / exported_desktop_filename(cfg, "app-a")).write_text(
        "[Desktop Entry]\nType=Application\nName=App A\n"
        "Exec=/usr/bin/wayport --mode hybrid --target alice@box.lan run -- /usr/bin/a\n"
        f"Icon={shared_icon}\n"
        "X-Wayport-Managed=true\n"
        f"X-Wayport-Target={cfg.target_id}\n"
        f"X-Wayport-VM={cfg.vm_slug}\n"
        "X-Wayport-App-Id=app-a\n",
        encoding="utf-8",
    )
    (paths.apps_dir / exported_desktop_filename(cfg, "app-b")).write_text(
        "[Desktop Entry]\nType=Application\nName=App B\n"
        "Exec=/usr/bin/wayport --mode hybrid --target alice@box.lan run -- /usr/bin/b\n"
        f"Icon={foreign_icon}\n"
        "X-Wayport-Managed=true\n"
        f"X-Wayport-Target={cfg.target_id}\n"
        f"X-Wayport-VM={cfg.vm_slug}\n"
        "X-Wayport-App-Id=app-b\n",
        encoding="utf-8",
    )
    assert remove_applications(cfg, [], remove_all=True, paths=paths) == 0
    assert shared_icon.exists()
    assert not foreign_icon.exists()
    assert (paths.apps_dir / "foreign.desktop").exists()


def test_remove_all_removes_tray_service_when_last_app_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    paths.systemd_user_dir.mkdir(parents=True, exist_ok=True)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    unit_path = paths.systemd_user_dir / cfg.systemd_service_name
    unit_path.write_text("[Unit]\n", encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        systemd_mod.shutil,
        "which",
        lambda name: "/usr/bin/systemctl" if name == "systemctl" else None,
    )

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(systemd_mod.subprocess, "run", fake_run)
    assert remove_applications(cfg, [], remove_all=True, paths=paths) == 0
    assert not unit_path.exists()
    assert ["systemctl", "--user", "disable", "--now", cfg.systemd_service_name] in calls


def test_list_guest_applications_prints_table(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    transport = FakeTransport()
    transport.apps = [
        AppEntry(id="firefox", name="Firefox"),
        AppEntry(id="org.kde.dolphin", name="Dolphin"),
    ]
    out = io.StringIO()
    rc = list_guest_applications(cfg, transport=transport, out=out)
    assert rc == 0
    text = out.getvalue()
    assert "APP ID" in text
    assert "APPLICATION NAME" in text
    assert "firefox" in text
    assert "Firefox" in text
    assert "org.kde.dolphin" in text
    assert "Dolphin" in text


def test_render_guest_daemon_service_unit_respects_custom_bin_dir_bug10(
    tmp_path: Path,
) -> None:
    base_cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    cfg_home = replace(base_cfg, guest_bin_dir="~/opt/wayport-bin")
    unit_home = render_guest_daemon_service_unit(cfg_home)
    assert (
        'ExecStart="%h/opt/wayport-bin/wayport" guest daemon --control-port 5000'
        in unit_home
    )
    assert "%h/.local/bin" not in unit_home
    assert "Wants=dbus.socket" in unit_home
    assert "After=dbus.socket" in unit_home
    assert "WantedBy=default.target" in unit_home
    assert "TimeoutStopSec=5" in unit_home

    cfg_abs = replace(base_cfg, guest_bin_dir="/opt/wayport/bin", vsock_control_port=5055)
    unit_abs = render_guest_daemon_service_unit(cfg_abs)
    assert (
        'ExecStart="/opt/wayport/bin/wayport" guest daemon --control-port 5055'
        in unit_abs
    )
    assert "%h/" not in unit_abs

    unit_default = render_guest_daemon_service_unit(base_cfg)
    assert (
        'ExecStart="%h/.local/bin/wayport" guest daemon --control-port 5000'
        in unit_default
    )


def test_render_host_tray_service_unit(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    unit = render_host_tray_service_unit(cfg, wayport_cmd=["/opt/wayport/bin/wayport"])
    assert "[Unit]" in unit
    assert "[Service]" in unit
    assert "[Install]" in unit
    assert "WantedBy=graphical-session.target" in unit
    assert (
        "ExecStart=/opt/wayport/bin/wayport tray-daemon --mode hybrid --target alice@box.lan"
        in unit
    )
    assert "Restart=always" in unit


def test_find_conflicting_active_tray_service(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths.systemd_user_dir.mkdir(parents=True, exist_ok=True)
    (paths.systemd_user_dir / "wayport-tray-other.service").write_text(
        "[Unit]\nDescription=wayport (other, mode=hybrid)\n"
        "[Service]\nExecStart=/usr/local/bin/wayport --mode hybrid --target u@other tray-daemon\n",
        encoding="utf-8",
    )
    (paths.systemd_user_dir / "wayport-tray-sshonly.service").write_text(
        "[Unit]\nDescription=wayport (sshonly, mode=ssh)\n"
        "[Service]\nExecStart=/usr/local/bin/wayport tray-daemon --mode ssh --target u@box\n",
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    def fake_systemctl(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    cfg_vsock = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    assert (
        find_conflicting_active_tray_service(
            cfg_vsock, paths=paths, run_systemctl=fake_systemctl
        )
        == "wayport-tray-other.service"
    )
    assert calls and calls[0][:4] == ["systemctl", "--user", "is-active", "--quiet"]

    cfg_other_port = _cfg(tmp_path, mode="vsock", vsock_cid=3, tray_port=5002)
    assert (
        find_conflicting_active_tray_service(
            cfg_other_port, paths=paths, run_systemctl=fake_systemctl
        )
        is None
    )

    cfg_ssh = _cfg(tmp_path, mode="ssh", vm_target="u@box")
    assert (
        find_conflicting_active_tray_service(
            cfg_ssh, paths=paths, run_systemctl=fake_systemctl
        )
        is None
    )


def test_enable_and_disable_tray_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        systemd_mod.shutil,
        "which",
        lambda name: "/usr/bin/systemctl" if name == "systemctl" else None,
    )

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(systemd_mod.subprocess, "run", fake_run)
    assert enable_tray_service(cfg, paths=paths) is True
    unit_path = paths.systemd_user_dir / cfg.systemd_service_name
    assert unit_path.is_file()
    assert "tray-daemon" in unit_path.read_text(encoding="utf-8")
    assert not list(paths.systemd_user_dir.glob(f".{unit_path.name}.tmp.*"))
    assert ["systemctl", "--user", "daemon-reload"] in calls
    assert ["systemctl", "--user", "enable", "--now", cfg.systemd_service_name] in calls
    assert ["systemctl", "--user", "restart", cfg.systemd_service_name] in calls

    disable_and_remove_tray_service(cfg, paths=paths)
    assert not unit_path.exists()
    assert ["systemctl", "--user", "disable", "--now", cfg.systemd_service_name] in calls


def test_enable_tray_service_skips_start_on_conflicting_port(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    paths.systemd_user_dir.mkdir(parents=True, exist_ok=True)
    other_unit = paths.systemd_user_dir / "wayport-tray-other.service"
    other_unit.write_text(
        "[Unit]\nDescription=wayport (other, mode=hybrid)\n"
        "[Service]\nExecStart=/usr/local/bin/wayport --mode hybrid --target u@other tray-daemon\n",
        encoding="utf-8",
    )
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    calls: list[list[str]] = []

    def fake_systemctl(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    assert enable_tray_service(cfg, paths=paths, run_systemctl=fake_systemctl) is False
    unit_path = paths.systemd_user_dir / cfg.systemd_service_name
    assert unit_path.is_file()
    assert not list(paths.systemd_user_dir.glob(f".{unit_path.name}.tmp.*"))
    assert calls == [
        ["systemctl", "--user", "is-active", "--quiet", "wayport-tray-other.service"],
        ["systemctl", "--user", "daemon-reload"],
    ]
    err = capsys.readouterr().err
    assert (
        "[TRAY-WARN] Active tray service 'wayport-tray-other.service' already owns "
        "AF_VSOCK port 5001; wrote wayport-tray-cid-3.service without starting it "
        "(pass --tray-port <PORT> to run both concurrently)."
    ) in err


def test_enable_tray_service_returns_false_without_systemctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    monkeypatch.setattr(systemd_mod.shutil, "which", lambda name: None)
    assert enable_tray_service(cfg, paths=paths) is False
    unit_path = paths.systemd_user_dir / cfg.systemd_service_name
    assert unit_path.is_file()


def test_export_prints_tray_ok_only_when_enable_returns_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    results = {"enabled": False}

    def fake_enable(cfg_arg: RuntimeConfig, *, paths: object = None) -> bool:
        return bool(results["enabled"])

    monkeypatch.setattr(exporter, "enable_tray_service", fake_enable)
    monkeypatch.setattr(
        exporter.shutil,
        "which",
        lambda name: "/usr/bin/systemctl" if name == "systemctl" else None,
    )

    def make_transport() -> FakeTransport:
        return FakeTransport(
            bundle=ExportBundleResponse(
                ok=True,
                items=[
                    ExportedAppItem(
                        app_id="firefox",
                        desktop_content=_desktop_text("Firefox", "firefox", "ff"),
                        icon_name="ff",
                        icon=None,
                    )
                ],
                missing=[],
            )
        )

    assert (
        export_applications(
            cfg,
            ["firefox"],
            transport=make_transport(),
            paths=paths,
            wayport_cmd=["/usr/bin/wayport"],
        )
        == 0
    )
    captured = capsys.readouterr()
    assert "[OK] Enabled & restarted host tray service" not in captured.out
    assert "systemctl --user is unavailable" not in captured.err

    results["enabled"] = True
    assert (
        export_applications(
            cfg,
            ["firefox"],
            transport=make_transport(),
            paths=paths,
            wayport_cmd=["/usr/bin/wayport"],
        )
        == 0
    )
    captured = capsys.readouterr()
    assert (
        f"[OK] Enabled & restarted host tray service: {cfg.systemd_service_name}"
        in captured.out
    )


def test_export_skips_desktop_with_empty_exec_and_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    broken = ExportedAppItem(
        app_id="broken",
        desktop_content="[Desktop Entry]\nType=Application\nName=Broken\nExec=\n",
        icon_name="",
        icon=None,
    )
    good = ExportedAppItem(
        app_id="good",
        desktop_content=_desktop_text("Good", "good", "good-icon"),
        icon_name="",
        icon=None,
    )
    transport = FakeTransport(
        bundle=ExportBundleResponse(ok=True, items=[broken, good], missing=[])
    )
    rc = export_applications(
        cfg,
        ["broken", "good"],
        transport=transport,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc == 0
    assert not (paths.apps_dir / exported_desktop_filename(cfg, "broken")).exists()
    assert (paths.apps_dir / exported_desktop_filename(cfg, "good")).is_file()
    err = capsys.readouterr().err
    assert (
        "[WARN] Skipping 'broken': Desktop entry Exec= line contains no executable command"
        in err
    )

    transport_only_broken = FakeTransport(
        bundle=ExportBundleResponse(ok=True, items=[broken], missing=[])
    )
    rc2 = export_applications(
        cfg,
        ["broken"],
        transport=transport_only_broken,
        paths=paths,
        wayport_cmd=["/usr/bin/wayport"],
    )
    assert rc2 == 1
    assert not (paths.apps_dir / exported_desktop_filename(cfg, "broken")).exists()


def test_ensure_tray_service_running_skips_conflicting_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _paths(tmp_path)
    paths.systemd_user_dir.mkdir(parents=True, exist_ok=True)
    (paths.systemd_user_dir / "wayport-tray-cid-4.service").write_text(
        "[Service]\nExecStart=/usr/bin/wayport tray-daemon --mode vsock --cid 4\n",
        encoding="utf-8",
    )
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    calls: list[list[str]] = []
    monkeypatch.setattr(systemd_mod.shutil, "which", lambda name: "/usr/bin/systemctl")

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        returncode = 0 if "wayport-tray-cid-4.service" in cmd else 3
        return subprocess.CompletedProcess(cmd, returncode)

    monkeypatch.setattr(systemd_mod.subprocess, "run", fake_run)
    ensure_tray_service_running(cfg, paths=paths)
    err = capsys.readouterr().err
    assert "[TRAY-NOTE]" in err
    assert "wayport-tray-cid-4.service" in err
    assert not (paths.systemd_user_dir / cfg.systemd_service_name).exists()


def test_install_guest_components_local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _paths(tmp_path)
    guest_bin = tmp_path / "guestbin"
    cfg = replace(
        _cfg(tmp_path, mode="vsock", vsock_cid=3),
        guest_bin_dir=str(guest_bin),
    )
    monkeypatch.setattr(exporter.shutil, "which", lambda name: None)
    rc = install_guest_components(cfg, local=True, paths=paths)
    assert rc == 0
    wrapper = guest_bin / "wayport"
    assert wrapper.is_file()
    assert os.access(wrapper, os.X_OK)
    assert (guest_bin / ".wayport-src" / "wayport" / "__init__.py").is_file()
    wrapper_text = wrapper.read_text(encoding="utf-8")
    assert str(guest_bin / ".wayport-src") in wrapper_text
    assert "WAYPORT_GUEST_PYTHON" in wrapper_text
    unit = paths.systemd_user_dir / "wayport-guest.service"
    assert unit.is_file()
    assert f'ExecStart="{guest_bin}/wayport" guest daemon --control-port 5000' in (
        unit.read_text(encoding="utf-8")
    )


def test_install_guest_components_remote_uses_transport(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    transport = FakeTransport()
    rc = install_guest_components(cfg, local=False, transport=transport, paths=paths)
    assert rc == 0
    assert transport.install_calls == [False]
