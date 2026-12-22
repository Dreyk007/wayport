# SPDX-License-Identifier: GPL-3.0-or-later
"""Stage 2 desktop entry engine, mimetypes policy, and safe icon persistence tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from wayport.config import HostPaths, RuntimeConfig, build_runtime_config, resolve_host_paths
from wayport.constants import ConfigError, ProtocolError
from wayport.desktop import (
    STANDARD_SCHEME_HANDLERS,
    canonicalize_app_id,
    exported_desktop_filename,
    extract_icon_name,
    filter_mimetypes_value,
    find_icon_file,
    format_badge,
    list_desktop_apps,
    parse_desktop_metadata,
    read_desktop_file,
    rewrite_exec_line,
    save_guest_icon,
    transform_desktop_file,
)


def _cfg(tmp_path: Path, **kwargs: object) -> RuntimeConfig:
    mode = str(kwargs.get("mode", "hybrid"))
    default_require = bool(kwargs.get("vm_target")) or mode in ("hybrid", "ssh")
    require_target = bool(kwargs.pop("require_target", default_require))
    env = {"HOME": str(tmp_path / "home")}
    return build_runtime_config(env=env, require_target=require_target, **kwargs)  # type: ignore[arg-type]


def _paths(tmp_path: Path) -> HostPaths:
    home = tmp_path / "host-home"
    return resolve_host_paths(env={}, home=home, uid=1000)


def test_canonicalize_app_id_validation() -> None:
    assert canonicalize_app_id("org.kde.dolphin.desktop") == "org.kde.dolphin"
    assert canonicalize_app_id("firefox") == "firefox"
    assert canonicalize_app_id("ai.opencode.desktop") == "ai.opencode"
    for bad in ("", "   ", "a/b", "a\\b", "..", "../evil", "a/../b", "x\x00y", "..foo"):
        with pytest.raises(ValueError):
            canonicalize_app_id(bad)


def test_list_desktop_apps_xdg_shadowing_hidden_nodisplay(tmp_path: Path) -> None:
    user_dir = tmp_path / "user-apps"
    system_dir = tmp_path / "sys-apps"
    user_dir.mkdir()
    system_dir.mkdir()

    (system_dir / "hiddenapp.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=System Hidden\nExec=/usr/bin/hidden\n",
        encoding="utf-8",
    )
    (user_dir / "hiddenapp.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=User Hidden\nExec=/usr/bin/hidden\n"
        "Hidden = true\n",
        encoding="utf-8",
    )
    (system_dir / "nodisplay.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=System NoDisplay\nExec=/usr/bin/nd\n",
        encoding="utf-8",
    )
    (user_dir / "nodisplay.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=User NoDisplay\nExec=/usr/bin/nd\n"
        "NoDisplay=true\n",
        encoding="utf-8",
    )
    (user_dir / "notapp.desktop").write_text(
        "[Desktop Entry]\nType=Link\nName=User Link\nExec=/usr/bin/x\n",
        encoding="utf-8",
    )
    (system_dir / "notapp.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=System Link\nExec=/usr/bin/x\n",
        encoding="utf-8",
    )
    (user_dir / "visible.desktop").write_text(
        "[Desktop Entry]\nType = Application\nName = Zebra App\nExec = /usr/bin/zebra\n",
        encoding="utf-8",
    )
    (system_dir / "visible.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Shadowed\nExec=/usr/bin/zebra\n",
        encoding="utf-8",
    )
    (system_dir / "alpha.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=alpha\nExec=/usr/bin/alpha\n",
        encoding="utf-8",
    )
    (system_dir / "noexec.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=No Exec\n",
        encoding="utf-8",
    )

    apps = list_desktop_apps([user_dir, system_dir])
    assert [app.id for app in apps] == ["alpha", "visible"]
    visible = next(app for app in apps if app.id == "visible")
    assert visible.name == "Zebra App"


def test_list_desktop_apps_expands_home_dynamically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "dyn-home"
    apps_dir = home / ".local" / "share" / "applications"
    apps_dir.mkdir(parents=True)
    (apps_dir / "demo.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Demo\nExec=/usr/bin/demo\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    apps = list_desktop_apps(["~/.local/share/applications"])
    assert [app.id for app in apps] == ["demo"]


def test_read_desktop_file_hidden_shadow_and_validation(tmp_path: Path) -> None:
    user_dir = tmp_path / "user"
    system_dir = tmp_path / "system"
    user_dir.mkdir()
    system_dir.mkdir()

    (user_dir / "foo.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Hidden Foo\nExec=/usr/bin/foo\nHidden=true\n",
        encoding="utf-8",
    )
    (system_dir / "foo.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=System Foo\nExec=/usr/bin/foo\n",
        encoding="utf-8",
    )
    (user_dir / "bar.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=User Bar\nExec=/usr/bin/bar\n",
        encoding="utf-8",
    )
    (system_dir / "bar.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=System Bar\nExec=/usr/bin/bar\n",
        encoding="utf-8",
    )

    assert read_desktop_file("foo", [user_dir, system_dir]) is None
    assert read_desktop_file("foo.desktop", [user_dir, system_dir]) is None
    bar = read_desktop_file("bar", [user_dir, system_dir])
    assert bar is not None
    assert "User Bar" in bar
    assert "System Bar" not in bar
    assert read_desktop_file("../etc/passwd", [user_dir, system_dir]) is None
    assert read_desktop_file("", [user_dir]) is None


def test_extract_icon_name_and_metadata_whitespace_tolerance() -> None:
    content = (
        "[Desktop Entry]\n"
        "Icon = my-icon \n"
        "Name = App\n"
        "X-Wayport-Target = hybrid:alice@vm\n"
        "X-Wayport-Managed = true\n"
        "\n"
        "[Desktop Action x]\n"
        "Icon=other-icon\n"
    )
    assert extract_icon_name(content) == "my-icon"
    meta = parse_desktop_metadata(content)
    assert meta["Icon"] == "my-icon"
    assert meta["Name"] == "App"
    assert meta["X-Wayport-Target"] == "hybrid:alice@vm"
    assert meta["X-Wayport-Managed"] == "true"
    assert extract_icon_name("[Desktop Entry]\nType=Application\n") == ""


def test_find_icon_file_allowlist_absolute_and_size_cap(tmp_path: Path) -> None:
    icons = tmp_path / "icons"
    icons.mkdir()
    (icons / "app.svg").write_bytes(b"<svg/>")
    (icons / "app2.png").write_bytes(b"PNG")
    (icons / "app3.xpm").write_bytes(b"XPM")
    (icons / "bad.exe").write_bytes(b"MZ")
    (icons / "bad.ico").write_bytes(b"ICO")
    (icons / "big.png").write_bytes(b"x" * 2048)
    (icons / "upper.PNG").write_bytes(b"UPPER")

    assert find_icon_file("app", [icons]) == (".svg", b"<svg/>")
    assert find_icon_file("app2", [icons]) == (".png", b"PNG")
    assert find_icon_file("app3", [icons]) == (".xpm", b"XPM")
    assert find_icon_file(str(icons / "upper.PNG"), []) == (".png", b"UPPER")
    assert find_icon_file("bad", [icons]) is None
    assert find_icon_file(str(icons / "app2.png"), []) == (".png", b"PNG")
    assert find_icon_file(str(icons / "bad.exe"), []) is None
    assert find_icon_file(str(icons / "bad.ico"), []) is None
    assert find_icon_file(str(icons / "big.png"), [], max_bytes=1024) is None
    assert find_icon_file("big", [icons], max_bytes=1024) is None
    assert find_icon_file("../app", [icons]) is None
    assert find_icon_file("a/b", [icons]) is None
    assert find_icon_file("", [icons]) is None


def test_format_badge_kmail_and_no_double_badge() -> None:
    assert format_badge("KMail", "ai") == "KMail [ai]"
    assert format_badge("KMail [ai]", "ai") == "KMail [ai]"
    assert format_badge("Firefox [AI]", "ai") == "Firefox [AI]"
    assert format_badge("KMail", "ai", "{name} ({vm})") == "KMail (ai)"
    assert format_badge("KMail (ai)", "ai", "{name} ({vm})") == "KMail (ai)"


def test_format_badge_custom_formats_no_substring_false_positive() -> None:
    # R2-3: unstripped affixes must never match unrelated substrings inside the name.
    assert format_badge("KMail", "ai", "{name} {vm}") == "KMail ai"
    assert format_badge("KMail ai", "ai", "{name} {vm}") == "KMail ai"
    assert format_badge("KMail", "ai", "{vm}: {name}") == "ai: KMail"
    assert format_badge("ai: KMail", "ai", "{vm}: {name}") == "ai: KMail"
    assert format_badge("KMail", "ai", "({vm}) {name}") == "(ai) KMail"
    assert format_badge("(ai) KMail", "ai", "({vm}) {name}") == "(ai) KMail"
    assert format_badge("KMail", "ai", "app [{vm}] :: {name}") == "app [ai] :: KMail"
    assert format_badge("app [ai] :: KMail", "ai", "app [{vm}] :: {name}") == (
        "app [ai] :: KMail"
    )
    assert format_badge("KMail", "ai", "X {name} Y {vm}") == "X KMail Y ai"
    assert format_badge("KMail [ai] custom", "ai", "{name} {vm}") == "KMail [ai] custom"


def test_filter_mimetypes_value_all_policies() -> None:
    raw = (
        "text/plain; x-scheme-handler/http; x-scheme-handler/HTTPS; "
        "x-scheme-handler/mailto; x-scheme-handler/slack; x-scheme-handler/tg; "
        "x-scheme-handler/ftp;"
    )
    assert filter_mimetypes_value(raw, "none") is None
    assert filter_mimetypes_value(raw, "custom-schemes") == (
        "x-scheme-handler/slack;x-scheme-handler/tg;"
    )
    assert filter_mimetypes_value(raw, "schemes") == (
        "x-scheme-handler/http;x-scheme-handler/HTTPS;x-scheme-handler/mailto;"
        "x-scheme-handler/slack;x-scheme-handler/tg;x-scheme-handler/ftp;"
    )
    assert filter_mimetypes_value(raw, "all") == (
        "text/plain;x-scheme-handler/http;x-scheme-handler/HTTPS;"
        "x-scheme-handler/mailto;x-scheme-handler/slack;x-scheme-handler/tg;"
        "x-scheme-handler/ftp;"
    )
    assert filter_mimetypes_value("   ;;", "all") is None
    assert filter_mimetypes_value("text/plain;", "schemes") is None
    assert filter_mimetypes_value("x-scheme-handler/http;", "custom-schemes") is None
    assert {"http", "https", "mailto", "ftp", "ftps", "file", "tel", "about"} <= (
        STANDARD_SCHEME_HANDLERS
    )


def test_rewrite_exec_line_env_handling_and_field_codes(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3, vm_target="dev-vm")
    cmd = ["/opt/wayport"]

    out = rewrite_exec_line('env VAR1=a VAR2="b c" app %U', cmd, cfg)
    assert "--mode vsock" in out
    assert "--cid 3" in out
    assert "--target dev-vm" in out
    assert 'run -- env VAR1=a "VAR2=b c" app %U' in out
    assert out.endswith(" %U")

    out_u = rewrite_exec_line("/usr/bin/env -u WAYLAND_DISPLAY app %U", cmd, cfg)
    assert "run -- env -u WAYLAND_DISPLAY app %U" in out_u

    out_i = rewrite_exec_line("env -i FOO=1 app", cmd, cfg)
    assert out_i.endswith("run -- env -i FOO=1 app")

    out_unset = rewrite_exec_line("/usr/bin/env --unset=FOO -C /tmp app", cmd, cfg)
    assert out_unset.endswith("run -- env --unset=FOO -C /tmp app")

    assert rewrite_exec_line("env firefox", cmd, cfg).endswith("run -- firefox")

    out_quoted = rewrite_exec_line(
        'env FOO=1 "/opt/My App/bin" --title="100%% Done" "%U"',
        cmd,
        cfg,
    )
    assert 'run -- env FOO=1 "/opt/My App/bin" "--title=100%% Done"' in out_quoted
    assert out_quoted.endswith(" %U")

    file_exec = rewrite_exec_line("/usr/bin/kate %F", cmd, cfg)
    assert file_exec.endswith("run -- /usr/bin/kate %F")

    qoder_exec = rewrite_exec_line("/opt/Qoder/qoder --open-file %U", cmd, cfg)
    assert "--open-file" not in qoder_exec
    assert "run -- /opt/Qoder/qoder %U" in qoder_exec


def test_rewrite_exec_line_rejects_empty_commands(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="vsock", vsock_cid=3)
    for bad in ("", "   ", "env", "/usr/bin/env", "%U", "env --"):
        with pytest.raises(ConfigError, match="no executable command"):
            rewrite_exec_line(bad, ["/opt/wayport"], cfg)
    with pytest.raises(ConfigError, match="no executable command"):
        transform_desktop_file(
            "[Desktop Entry]\nType=Application\nName=Broken\nExec =\n",
            app_id="broken",
            cfg=cfg,
            wayport_cmd=["/opt/wayport"],
        )


def test_transform_desktop_file_whitespace_tolerant_and_section_aware(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    raw = (
        "[Desktop Entry]\n"
        "Type = Application\n"
        "Name = Demo App\n"
        "Name[ru] = Демо\n"
        "TryExec = /usr/bin/demo\n"
        "DBusActivatable = true\n"
        "Path = /guest/home/dir\n"
        "Icon = demo-icon\n"
        "MimeType = text/plain;x-scheme-handler/slack;x-scheme-handler/http;\n"
        "Exec = /usr/bin/demo --flag %U\n"
        "X-Wayport-Managed = false\n"
        "X-Wayport-Custom = keep-me-out\n"
        "\n"
        "[Desktop Action new-window]\n"
        "Name = New Window\n"
        "Icon = action-icon\n"
        "TryExec = /usr/bin/demo\n"
        "DBusActivatable = true\n"
        "Path = /guest/action/dir\n"
        "Exec = /usr/bin/demo --new-window\n"
    )
    out = transform_desktop_file(
        raw,
        app_id="demo.desktop",
        cfg=cfg,
        wayport_cmd=["/opt/wayport"],
        host_icon_path="/host/icons/demo.svg",
        mimetypes_policy="custom-schemes",
    )
    lines = out.splitlines()
    prefix = "/opt/wayport --mode hybrid --target alice@box.lan run --"
    assert "TryExec" not in out
    assert "DBusActivatable=true" not in out
    assert lines.count("DBusActivatable=false") == 1
    assert not any(line.startswith("Path") for line in lines)
    assert f"Exec={prefix} /usr/bin/demo --flag %U" in lines
    assert f"Exec={prefix} /usr/bin/demo --new-window" in lines
    assert "Name=Demo App [box.lan]" in lines
    assert "Name[ru]=Демо [box.lan]" in lines
    action_block = lines[lines.index("[Desktop Action new-window]"):]
    assert any("New Window" in line for line in action_block)
    assert not any("New Window [box.lan]" in line for line in action_block)
    assert not any("DBusActivatable" in line for line in action_block)
    assert lines.index("[Desktop Entry]") < lines.index("DBusActivatable=false") < (
        lines.index("[Desktop Action new-window]")
    )
    assert "Icon=/host/icons/demo.svg" in lines
    assert "Icon = action-icon" in action_block
    assert "MimeType=text/plain;x-scheme-handler/slack;x-scheme-handler/http;" not in out
    assert "MimeType=x-scheme-handler/slack;" in lines
    assert "X-Wayport-Custom" not in out
    assert lines.count("X-Wayport-Managed=true") == 1
    assert "X-Wayport-Managed=false" not in lines
    assert f"X-Wayport-Target={cfg.target_id}" in lines
    assert f"X-Wayport-Cache-Key={cfg.target_cache_key}" in lines
    assert f"X-Wayport-VM={cfg.vm_slug}" in lines
    assert "X-Wayport-App-Id=demo" in lines
    # Ownership metadata must be the tail of [Desktop Entry], before the action section.
    action_index = lines.index("[Desktop Action new-window]")
    entry_block = [line for line in lines[:action_index] if line]
    assert entry_block[-5:] == [
        "X-Wayport-Managed=true",
        f"X-Wayport-Target={cfg.target_id}",
        f"X-Wayport-Cache-Key={cfg.target_cache_key}",
        f"X-Wayport-VM={cfg.vm_slug}",
        "X-Wayport-App-Id=demo",
    ]


def test_transform_desktop_file_appends_icon_and_applies_mimetype_policies(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="ssh", vm_target="user@box.lan")
    raw = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=App\n"
        "Exec=/usr/bin/app\n"
        "MimeType=text/plain;x-scheme-handler/http;x-scheme-handler/slack;\n"
    )
    out_none = transform_desktop_file(
        raw,
        app_id="app",
        cfg=cfg,
        wayport_cmd=["/opt/wayport"],
        host_icon_path="/host/icons/app.png",
        mimetypes_policy="none",
    )
    assert "MimeType" not in out_none
    assert "Icon=/host/icons/app.png" in out_none.splitlines()

    out_schemes = transform_desktop_file(
        raw,
        app_id="app",
        cfg=cfg,
        wayport_cmd=["/opt/wayport"],
        mimetypes_policy="schemes",
    )
    assert "MimeType=x-scheme-handler/http;x-scheme-handler/slack;" in out_schemes.splitlines()
    assert "Icon=" not in out_schemes

    out_all = transform_desktop_file(
        raw,
        app_id="app",
        cfg=cfg,
        wayport_cmd=["/opt/wayport"],
        mimetypes_policy="all",
    )
    assert "MimeType=text/plain;x-scheme-handler/http;x-scheme-handler/slack;" in (
        out_all.splitlines()
    )


def test_exported_desktop_filename_uses_cache_key_and_canonical_id(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    name = exported_desktop_filename(cfg, "org.kde.dolphin.desktop")
    assert name == f"wayport-{cfg.target_cache_key}-org.kde.dolphin.desktop"


def test_save_guest_icon_validation_and_atomic_write(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path, mode="hybrid", vm_target="alice@box.lan")
    paths = _paths(tmp_path)

    for good_ext in (".svg", ".png", ".xpm", "PNG"):
        saved = save_guest_icon(b"DATA", good_ext, cfg=cfg, app_id="firefox", paths=paths)
        assert saved.is_file()
        assert saved.read_bytes() == b"DATA"
        assert saved.parent == paths.icons_dir
    expected_png = paths.icons_dir / f"{cfg.target_cache_key}-firefox.png"
    assert expected_png.is_file()
    assert not list(paths.icons_dir.glob(".*.tmp.*"))

    for bad_ext in (".exe", ".ico", "sh", ""):
        with pytest.raises((ConfigError, ValueError, ProtocolError)):
            save_guest_icon(b"DATA", bad_ext, cfg=cfg, app_id="firefox", paths=paths)

    with pytest.raises(ProtocolError):
        save_guest_icon(b"", ".png", cfg=cfg, app_id="firefox", paths=paths)
    with pytest.raises(ProtocolError):
        save_guest_icon(
            b"x" * 64, ".png", cfg=cfg, app_id="firefox", paths=paths, max_bytes=32
        )
    with pytest.raises(ValueError):
        save_guest_icon(b"DATA", ".png", cfg=cfg, app_id="../evil", paths=paths)
