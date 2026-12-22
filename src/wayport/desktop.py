# SPDX-License-Identifier: GPL-3.0-or-later
"""Guest `.desktop` discovery, section-aware rewriting, badges, and safe icon persistence."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Sequence
from pathlib import Path

from wayport.config import HostPaths, RuntimeConfig
from wayport.constants import (
    DESKTOP_APP_SEARCH_DIRS,
    DESKTOP_BADGE_FORMAT,
    ICON_SEARCH_DIRS,
    ConfigError,
    MimeTypesPolicy,
    ProtocolError,
)
from wayport.protocol import AppEntry

ALLOWED_ICON_EXTENSIONS: frozenset[str] = frozenset({".svg", ".png", ".xpm"})
DEFAULT_MAX_ICON_BYTES: int = 4 * 1024 * 1024

STANDARD_SCHEME_HANDLERS: frozenset[str] = frozenset({
    "http",
    "https",
    "ftp",
    "ftps",
    "mailto",
    "about",
    "data",
    "javascript",
    "file",
    "tel",
    "sms",
    "urn",
    "webcal",
    "webcals",
})

_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*$")
_KEY_VALUE_RE = re.compile(r"^\s*([A-Za-z0-9-]+(?:\[[^\]]+\])?)\s*=\s*(.*)$")
_FIELD_CODE_RE = re.compile(r"%[fFuUickdDnNvm]")
_URL_FIELD_CODE_RE = re.compile(r"%[uU]")
_FILE_FIELD_CODE_RE = re.compile(r"%[fF]")
_PERCENT_SENTINEL = "\x00WAYPORT_PERCENT\x00"
_DESKTOP_RESERVED_CHARS = frozenset(' \t\n"\'\\><~|&;$*?#()`')


def canonicalize_app_id(app_id: str) -> str:
    """Canonicalizes a desktop application id by stripping one `.desktop` suffix.

    Rejects empty ids, NUL bytes, path separators, and `..` components.
    """
    if not isinstance(app_id, str):
        raise ConfigError(f"Invalid application id: {app_id!r}")
    raw = app_id.strip()
    if not raw:
        raise ConfigError("Application id must not be empty")
    if "\x00" in raw or "/" in raw or "\\" in raw:
        raise ConfigError(f"Invalid application id {app_id!r}: path separators are not allowed")
    if ".." in raw:
        raise ConfigError(f"Invalid application id {app_id!r}: '..' components are not allowed")
    if raw.endswith(".desktop") and len(raw) > len(".desktop"):
        raw = raw[: -len(".desktop")]
    if not raw:
        raise ConfigError(f"Invalid application id {app_id!r}")
    return raw


def _desktop_entry_pairs(content: str) -> dict[str, str]:
    """Returns `[Desktop Entry]` key/value pairs, tolerating whitespace around `=`."""
    pairs: dict[str, str] = {}
    current_section: str | None = None
    for raw_line in content.splitlines():
        header = _SECTION_RE.match(raw_line)
        if header:
            current_section = f"[{header.group(1).strip()}]"
            continue
        if current_section != "[Desktop Entry]":
            continue
        kv = _KEY_VALUE_RE.match(raw_line)
        if kv:
            pairs[kv.group(1)] = kv.group(2).strip()
    return pairs


def parse_desktop_metadata(content: str) -> dict[str, str]:
    """Reads `[Desktop Entry]` key/value pairs for ownership and icon inspection."""
    return _desktop_entry_pairs(content)


def _is_true(value: str | None) -> bool:
    return value is not None and value.strip().lower() == "true"


def _expand_search_dir(raw_dir: str | Path) -> Path:
    if isinstance(raw_dir, Path):
        return raw_dir.expanduser()
    return Path(raw_dir).expanduser()


def list_desktop_apps(
    search_dirs: Sequence[str | Path] = DESKTOP_APP_SEARCH_DIRS,
) -> list[AppEntry]:
    """Lists visible guest applications honoring XDG desktop-entry shadowing rules.

    The first directory containing `<app_id>.desktop` wins unconditionally, even when
    that file is `Hidden=true`, `NoDisplay=true`, or not an `Application`.
    """
    seen: set[str] = set()
    apps: list[AppEntry] = []
    for raw_dir in search_dirs:
        directory = _expand_search_dir(raw_dir)
        try:
            if not directory.is_dir():
                continue
            entries = sorted(directory.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for cand in entries:
            name = cand.name
            if not name.endswith(".desktop") or len(name) <= len(".desktop"):
                continue
            app_id = name[: -len(".desktop")]
            if app_id in seen:
                continue
            seen.add(app_id)
            try:
                if not cand.is_file():
                    continue
                txt = cand.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            meta = _desktop_entry_pairs(txt)
            if meta.get("Type") != "Application":
                continue
            if _is_true(meta.get("Hidden")) or _is_true(meta.get("NoDisplay")):
                continue
            app_name = meta.get("Name")
            exec_val = meta.get("Exec")
            if not app_name or not exec_val:
                continue
            apps.append(AppEntry(id=app_id, name=app_name))
    apps.sort(key=lambda item: (item.name.casefold(), item.id))
    return apps


def read_desktop_file(
    app_id: str,
    search_dirs: Sequence[str | Path] = DESKTOP_APP_SEARCH_DIRS,
) -> str | None:
    """Reads the highest-priority `<app_id>.desktop`, honoring `Hidden=true` deletion."""
    try:
        canonical = canonicalize_app_id(app_id)
    except (ValueError, ConfigError):
        return None
    filename = f"{canonical}.desktop"
    for raw_dir in search_dirs:
        cand = _expand_search_dir(raw_dir) / filename
        try:
            if not cand.is_file():
                continue
            content = cand.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _is_true(_desktop_entry_pairs(content).get("Hidden")):
            return None
        return content
    return None


def extract_icon_name(desktop_content: str) -> str:
    """Extracts the unlocalized `Icon` value from `[Desktop Entry]`."""
    return _desktop_entry_pairs(desktop_content).get("Icon", "").strip()


def _read_icon_candidate(path: Path, *, max_bytes: int) -> tuple[str, bytes] | None:
    try:
        if not path.is_file():
            return None
        st = path.stat()
    except OSError:
        return None
    if not (0 < st.st_size <= max_bytes):
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not (0 < len(data) <= max_bytes):
        return None
    return path.suffix.lower(), data


def find_icon_file(
    icon_name: str,
    search_dirs: Sequence[str | Path] = ICON_SEARCH_DIRS,
    *,
    max_bytes: int = DEFAULT_MAX_ICON_BYTES,
) -> tuple[str, bytes] | None:
    """Locates an icon file, allowing only `.svg`/`.png`/`.xpm` payloads within `max_bytes`."""
    if not icon_name or "\x00" in icon_name:
        return None
    if os.path.isabs(icon_name):
        cand = Path(icon_name)
        if cand.suffix.lower() in ALLOWED_ICON_EXTENSIONS:
            found = _read_icon_candidate(cand, max_bytes=max_bytes)
            if found is not None:
                return found
    else:
        if "/" in icon_name or "\\" in icon_name or ".." in icon_name:
            return None
        for raw_dir in search_dirs:
            base = _expand_search_dir(raw_dir)
            for ext in (".svg", ".png", ".xpm"):
                found = _read_icon_candidate(base / f"{icon_name}{ext}", max_bytes=max_bytes)
                if found is not None:
                    return found
    return None


def format_badge(
    name: str,
    vm_label: str,
    badge_format: str = DESKTOP_BADGE_FORMAT,
) -> str:
    """Appends the VM badge unless the bracketed label or format affix is already present."""
    if vm_label:
        marker = f"[{vm_label}]"
        if marker.lower() in name.lower():
            return name
        if badge_format.startswith("{name}"):
            affix = badge_format.format(name="", vm=vm_label)
            if affix and name.lower().endswith(affix.lower()):
                return name
        elif badge_format.endswith("{name}"):
            affix = badge_format.format(name="", vm=vm_label)
            if affix and name.lower().startswith(affix.lower()):
                return name
        else:
            stripped_affix = badge_format.format(name="", vm=vm_label).strip()
            if (
                stripped_affix
                and stripped_affix != vm_label
                and stripped_affix.lower() in name.lower()
            ):
                return name
    return badge_format.format(name=name, vm=vm_label)


def _desktop_quote(arg: str) -> str:
    """Quotes a token for a desktop `Exec=` value, escaping literal `%` as `%%`."""
    escaped_pct = arg.replace("%", "%%")
    if not escaped_pct or any(ch in _DESKTOP_RESERVED_CHARS for ch in escaped_pct):
        escaped = (
            escaped_pct.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
        )
        return f'"{escaped}"'
    return escaped_pct


def _parse_env_prefix(tokens: list[str]) -> list[str]:
    """Parses a leading `env` invocation, preserving flags and `NAME=VALUE` assignments."""
    if not tokens or tokens[0] not in ("env", "/usr/bin/env", "/bin/env"):
        return tokens
    preserved: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in ("-i", "--ignore-environment"):
            preserved.append(tok)
            i += 1
            continue
        if tok in ("-u", "--unset"):
            preserved.append(tok)
            if i + 1 < len(tokens):
                preserved.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("--unset=") or (tok.startswith("-u") and len(tok) > 2):
            preserved.append(tok)
            i += 1
            continue
        if tok in ("-C", "--chdir"):
            preserved.append(tok)
            if i + 1 < len(tokens):
                preserved.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("--chdir=") or (tok.startswith("-C") and len(tok) > 2):
            preserved.append(tok)
            i += 1
            continue
        if "=" in tok and not tok.startswith("-"):
            preserved.append(tok)
            i += 1
            continue
        if tok.startswith("-"):
            preserved.append(tok)
            i += 1
            continue
        break
    rest = tokens[i:]
    if not preserved:
        return rest
    return ["env", *preserved, *rest]


def rewrite_exec_line(
    exec_val: str,
    wayport_cmd: Sequence[str],
    cfg: RuntimeConfig,
) -> str:
    """Rewrites a guest `.desktop` `Exec=` line to invoke `wayport ... run -- <cmd>`."""
    try:
        tokens = shlex.split(exec_val)
    except ValueError:
        tokens = exec_val.split()

    has_url_code = bool(_URL_FIELD_CODE_RE.search(exec_val.replace("%%", _PERCENT_SENTINEL)))
    has_file_code = bool(_FILE_FIELD_CODE_RE.search(exec_val.replace("%%", _PERCENT_SENTINEL)))

    inner_tokens: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if (
            tok in ("--open-file", "--open-url")
            and i + 1 < len(tokens)
            and re.fullmatch(r"%[fFuU]", tokens[i + 1])
        ):
            i += 2
            continue
        protected = tok.replace("%%", _PERCENT_SENTINEL)
        cleaned = _FIELD_CODE_RE.sub("", protected)
        cleaned = cleaned.replace(_PERCENT_SENTINEL, "%")
        if cleaned:
            inner_tokens.append(cleaned)
        i += 1

    inner_tokens = _parse_env_prefix(inner_tokens)
    if not inner_tokens:
        raise ConfigError("Desktop entry Exec= line contains no executable command")

    prefix = [*wayport_cmd, *cfg.cli_target_args(), "run", "--"]
    rewritten = " ".join(_desktop_quote(tok) for tok in [*prefix, *inner_tokens])
    if has_url_code:
        rewritten += " %U"
    elif has_file_code:
        rewritten += " %F"
    return rewritten


def filter_mimetypes_value(raw_value: str, policy: MimeTypesPolicy) -> str | None:
    """Filters a semicolon-separated `MimeType` value according to `policy`."""
    if policy == "none":
        return None
    tokens = [part.strip() for part in raw_value.split(";") if part.strip()]
    if policy == "custom-schemes":
        kept = [
            tok
            for tok in tokens
            if tok.lower().startswith("x-scheme-handler/")
            and tok.split("/", 1)[1].lower() not in STANDARD_SCHEME_HANDLERS
        ]
    elif policy == "schemes":
        kept = [tok for tok in tokens if tok.lower().startswith("x-scheme-handler/")]
    else:
        kept = list(tokens)
    if not kept:
        return None
    return ";".join(kept) + ";"


def transform_desktop_file(
    content: str,
    *,
    app_id: str,
    cfg: RuntimeConfig,
    wayport_cmd: Sequence[str],
    host_icon_path: str | None = None,
    mimetypes_policy: MimeTypesPolicy | None = None,
) -> str:
    """Transforms a guest `.desktop` file into a host launcher owned by this target."""
    effective_policy: MimeTypesPolicy = (
        mimetypes_policy if mimetypes_policy is not None else cfg.mimetypes
    )
    canonical_id = canonicalize_app_id(app_id)
    cmd_prefix = list(wayport_cmd)

    out: list[str] = []
    current_section: str | None = None
    section_start = 0
    saw_icon = False
    entry_flushed = True

    def flush_entry_section() -> None:
        nonlocal entry_flushed
        if entry_flushed:
            return
        pending: list[str] = []
        if host_icon_path is not None and not saw_icon:
            pending.append(f"Icon={host_icon_path}")
        pending.extend([
            "X-Wayport-Managed=true",
            f"X-Wayport-Target={cfg.target_id}",
            f"X-Wayport-Cache-Key={cfg.target_cache_key}",
            f"X-Wayport-VM={cfg.vm_slug}",
            f"X-Wayport-App-Id={canonical_id}",
        ])
        insert_at = len(out)
        while insert_at > section_start and out[insert_at - 1].strip() == "":
            insert_at -= 1
        out[insert_at:insert_at] = pending
        entry_flushed = True

    for raw_line in content.splitlines():
        header = _SECTION_RE.match(raw_line)
        if header:
            flush_entry_section()
            out.append(raw_line)
            current_section = f"[{header.group(1).strip()}]"
            section_start = len(out)
            if current_section == "[Desktop Entry]":
                entry_flushed = False
                saw_icon = False
            continue

        kv = _KEY_VALUE_RE.match(raw_line)
        if not kv:
            out.append(raw_line)
            continue

        key = kv.group(1)
        value = kv.group(2)
        in_entry = current_section == "[Desktop Entry]"
        in_action = bool(
            current_section
            and current_section.startswith("[Desktop Action ")
            and current_section.endswith("]")
        )

        if in_entry or in_action:
            if key == "Exec":
                out.append(f"Exec={rewrite_exec_line(value.strip(), cmd_prefix, cfg)}")
                continue
            if key == "DBusActivatable":
                if in_entry:
                    out.append("DBusActivatable=false")
                continue
            if key in ("TryExec", "Path"):
                continue

        if in_entry:
            if key == "Name" or (key.startswith("Name[") and key.endswith("]")):
                out.append(f"{key}={format_badge(value, cfg.vm_label, cfg.badge_format)}")
                continue
            if key == "Icon":
                saw_icon = True
                if host_icon_path is not None:
                    out.append(f"Icon={host_icon_path}")
                else:
                    out.append(raw_line)
                continue
            if key == "MimeType":
                filtered = filter_mimetypes_value(value, effective_policy)
                if filtered is not None:
                    out.append(f"MimeType={filtered}")
                continue
            if key.startswith("X-Wayport-"):
                continue

        out.append(raw_line)

    flush_entry_section()
    if not out:
        return ""
    return "\n".join(out) + "\n"


def exported_desktop_filename(cfg: RuntimeConfig, app_id: str) -> str:
    """Returns the collision-free host `.desktop` filename for an exported application."""
    return f"wayport-{cfg.target_cache_key}-{canonicalize_app_id(app_id)}.desktop"


def normalized_icon_extension(ext: str) -> str:
    """Normalizes an icon extension (leading dot, lowercase) and validates it."""
    norm = (ext or "").strip().lower()
    if norm and not norm.startswith("."):
        norm = f".{norm}"
    if norm not in ALLOWED_ICON_EXTENSIONS:
        raise ConfigError(f"Unsupported icon extension {ext!r}; allowed: .svg, .png, .xpm")
    return norm


def save_guest_icon(
    raw_bytes: bytes,
    ext: str,
    *,
    cfg: RuntimeConfig,
    app_id: str,
    paths: HostPaths,
    max_bytes: int = DEFAULT_MAX_ICON_BYTES,
) -> Path:
    """Atomically persists a validated guest icon inside `paths.icons_dir`."""
    norm_ext = normalized_icon_extension(ext)
    if not raw_bytes or len(raw_bytes) > max_bytes:
        raise ProtocolError(
            f"Invalid icon payload size ({len(raw_bytes)} bytes); expected 1..{max_bytes}"
        )
    canonical_id = canonicalize_app_id(app_id)
    paths.icons_dir.mkdir(parents=True, exist_ok=True)
    target = paths.icons_dir / f"{cfg.target_cache_key}-{canonical_id}{norm_ext}"
    tmp = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    tmp.write_bytes(raw_bytes)
    tmp.chmod(0o644)
    os.replace(tmp, target)
    return target
