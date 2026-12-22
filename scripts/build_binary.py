#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic Nuitka `--mode=onefile` single-binary builder for wayport.

The source tree in `src/` is never modified: sources are copied into a staging
directory under `--build-dir` and `_EMBEDDED_BUILD_ID` is injected there only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_PACKAGE_DIR = REPO_ROOT / "src" / "wayport"

_BUILD_ID_PLACEHOLDER = "_EMBEDDED_BUILD_ID: str | None = None"
_VERSION_RE = re.compile(r'^__version__\s*=\s*"([^"]+)"', re.MULTILINE)
_ELF_MAGIC = b"\x7fELF"

ENTRYPOINT_SOURCE = """\
# SPDX-License-Identifier: GPL-3.0-or-later
from wayport.__main__ import run_entrypoint

if __name__ == "__main__":
    run_entrypoint()
"""


def compute_source_build_id(package_root: Path = SRC_PACKAGE_DIR) -> str:
    """Computes the deterministic 12-hex-character digest of `wayport/**/*.py`."""
    sources = sorted(
        package_root.rglob("*.py"),
        key=lambda p: p.relative_to(package_root).as_posix(),
    )
    digest = hashlib.sha256()
    for source in sources:
        rel_path = source.relative_to(package_root).as_posix()
        digest.update(rel_path.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(source.read_bytes())
        digest.update(b"\x00")
    return digest.hexdigest()[:12]


def read_source_version(init_path: Path = SRC_PACKAGE_DIR / "__init__.py") -> str:
    """Reads `__version__` from the source tree without importing it."""
    match = _VERSION_RE.search(init_path.read_text(encoding="utf-8"))
    if match is None:
        raise RuntimeError(f"Cannot find __version__ in {init_path}")
    return match.group(1)


def inject_embedded_build_id(init_path: Path, build_id: str) -> None:
    """Rewrites the `_EMBEDDED_BUILD_ID` placeholder line to embed `build_id`."""
    content = init_path.read_text(encoding="utf-8")
    if _BUILD_ID_PLACEHOLDER not in content:
        raise RuntimeError(f"Marker line {_BUILD_ID_PLACEHOLDER!r} not found in {init_path}")
    replaced = content.replace(
        _BUILD_ID_PLACEHOLDER,
        f'_EMBEDDED_BUILD_ID: str | None = "{build_id}"',
        1,
    )
    if replaced == content:
        raise RuntimeError(f"Failed to inject _EMBEDDED_BUILD_ID into {init_path}")
    init_path.write_text(replaced, encoding="utf-8")


def stage_sources(src_package_dir: Path, build_dir: Path, build_id: str) -> Path:
    """Copies `src/wayport` into `<build_dir>/staged_src/wayport` and embeds `build_id`."""
    staged_src_root = build_dir / "staged_src"
    if staged_src_root.exists():
        shutil.rmtree(staged_src_root)
    staged_src_root.mkdir(parents=True, exist_ok=True)
    staged_package = staged_src_root / "wayport"
    shutil.copytree(
        src_package_dir,
        staged_package,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    inject_embedded_build_id(staged_package / "__init__.py", build_id)
    return staged_src_root


def write_entrypoint(build_dir: Path) -> Path:
    entry_path = build_dir / "wayport_entry.py"
    entry_path.write_text(ENTRYPOINT_SOURCE, encoding="utf-8")
    return entry_path


def find_patchelf(env: dict[str, str]) -> str | None:
    """Locates `patchelf` on PATH or beside the running Python interpreter."""
    python_dirs: list[Path] = []
    for candidate_dir in (Path(sys.executable).parent, Path(sys.executable).resolve().parent):
        if candidate_dir not in python_dirs:
            python_dirs.append(candidate_dir)
    prefix = os.pathsep.join(str(bin_dir) for bin_dir in python_dirs)
    existing_path = env.get("PATH", "")
    env["PATH"] = prefix + (os.pathsep + existing_path if existing_path else "")
    found = shutil.which("patchelf", path=env["PATH"])
    if found is not None:
        return found
    for bin_dir in python_dirs:
        beside_python = bin_dir / "patchelf"
        if beside_python.is_file() and os.access(beside_python, os.X_OK):
            return str(beside_python)
    return None


def _build_nuitka_command(
    *,
    python_bin: str,
    version: str,
    out_dir: Path,
    entry_path: Path,
) -> list[str]:
    return [
        python_bin,
        "-m",
        "nuitka",
        "--mode=onefile",
        "--deployment",
        "--onefile-cache-mode=cached",
        "--onefile-tempdir-spec={CACHE_DIR}/wayport/{VERSION}",
        "--company-name=wayport",
        "--product-name=wayport",
        f"--product-version={version}",
        "--include-package=wayport",
        f"--output-dir={out_dir}",
        "--output-filename=wayport",
        "--remove-output",
        "--assume-yes-for-downloads",
        str(entry_path),
    ]


def _locate_built_binary(out_dir: Path) -> Path | None:
    for candidate in (out_dir / "wayport.bin", out_dir / "wayport"):
        if candidate.is_file():
            with candidate.open("rb") as handle:
                if handle.read(4) == _ELF_MAGIC:
                    return candidate
    return None


def _install_binary_atomically(built: Path, output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = output.with_name(f".{output.name}.tmp.{os.getpid()}")
    try:
        shutil.copyfile(built, tmp_output)
        tmp_output.chmod(0o755)
        os.replace(tmp_output, output)
    except BaseException:
        tmp_output.unlink(missing_ok=True)
        raise


def run_smoke_tests(output: Path, *, build_id: str, version: str) -> list[str]:
    """Verifies the compiled ELF binary with fast configuration-free smoke tests."""
    failures: list[str] = []
    expected_version_line = f"wayport {version} (build {build_id})"

    with tempfile.TemporaryDirectory(prefix="wayport-build-smoke-") as tmp_home:
        home = Path(tmp_home)
        runtime_dir = home / "runtime"
        runtime_dir.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "XDG_RUNTIME_DIR": str(runtime_dir),
        }
        for key in ("WAYPORT_CONFIG", "WAYPORT_MODE", "WAYPORT_TARGET", "WAYPORT_CID"):
            env.pop(key, None)

        version_proc = subprocess.run(
            [str(output), "--version"],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            check=False,
        )
        if version_proc.returncode != 0 or expected_version_line not in version_proc.stdout:
            failures.append(
                f"--version failed (rc={version_proc.returncode}, "
                f"stdout={version_proc.stdout.strip()!r}, "
                f"stderr={version_proc.stderr.strip()!r})"
            )
        else:
            print(f"[smoke] {output} --version -> {version_proc.stdout.strip()}")

        config_proc = subprocess.run(
            [str(output), "config", "show", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            check=False,
        )
        if config_proc.returncode == 0:
            try:
                config_data = json.loads(config_proc.stdout)
            except json.JSONDecodeError as exc:
                failures.append(f"config show --json produced invalid JSON: {exc}")
            else:
                if isinstance(config_data, dict) and "mode" in config_data:
                    print(
                        f"[smoke] {output} config show --json -> mode="
                        f"{config_data['mode']!r} OK"
                    )
                else:
                    failures.append("config show --json output is missing 'mode'")
        else:
            failures.append(
                f"config show --json failed (rc={config_proc.returncode}, "
                f"stderr={config_proc.stderr.strip()!r})"
            )

        short_flags_proc = subprocess.run(
            [str(output), "-m", "ssh", "-c", "zstd", "config", "show", "--json"],
            capture_output=True,
            text=True,
            env=env,
            timeout=180,
            check=False,
        )
        if short_flags_proc.returncode == 0:
            try:
                short_flags_data = json.loads(short_flags_proc.stdout)
            except json.JSONDecodeError as exc:
                failures.append(
                    f"-m ssh -c zstd config show --json produced invalid JSON: {exc}"
                )
            else:
                if (
                    isinstance(short_flags_data, dict)
                    and short_flags_data.get("mode") == "ssh"
                    and short_flags_data.get("compression") == "zstd"
                ):
                    print(
                        f"[smoke] {output} -m ssh -c zstd config show --json -> "
                        "mode='ssh' compression='zstd' OK"
                    )
                else:
                    failures.append(
                        "-m ssh -c zstd config show --json unexpected payload: "
                        f"{short_flags_data!r}"
                    )
        else:
            failures.append(
                f"-m ssh -c zstd config show --json failed (rc={short_flags_proc.returncode}, "
                f"stderr={short_flags_proc.stderr.strip()!r})"
            )

        wrapper_proc = subprocess.run(
            [
                str(output),
                "guest",
                "wrapper",
                "--inner",
                "-c",
                "none",
                "--no-portal-routing",
                "--no-singleton-takeover",
                "--",
                "/bin/sh",
                "-c",
                "exit 42",
            ],
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        if wrapper_proc.returncode != 42:
            stderr_text = wrapper_proc.stderr.decode("utf-8", errors="replace").strip()
            failures.append(
                f"guest wrapper --inner /bin/sh -c 'exit 42' returned "
                f"rc={wrapper_proc.returncode} (expected 42), stderr={stderr_text!r}"
            )
        else:
            print(
                f"[smoke] {output} guest wrapper --inner -c none -- /bin/sh -c 'exit 42' "
                "-> rc=42 OK"
            )

        ping_proc = subprocess.run(
            [str(output), "guest", "daemon", "--oneshot"],
            input=b'{"op":"ping"}\n',
            capture_output=True,
            env=env,
            timeout=180,
            check=False,
        )
        if ping_proc.returncode != 0:
            failures.append(
                f"guest daemon --oneshot failed (rc={ping_proc.returncode}, "
                f"stderr={ping_proc.stderr.decode('utf-8', errors='replace').strip()!r})"
            )
        else:
            lines = [
                line
                for line in ping_proc.stdout.decode("utf-8", errors="replace").splitlines()
                if line.strip()
            ]
            try:
                ping_data = json.loads(lines[0]) if lines else {}
            except json.JSONDecodeError as exc:
                failures.append(f"guest daemon --oneshot produced invalid JSON: {exc}")
            else:
                if (
                    isinstance(ping_data, dict)
                    and ping_data.get("ok") is True
                    and ping_data.get("version") == version
                    and ping_data.get("build_id") == build_id
                ):
                    print(
                        f"[smoke] {output} guest daemon --oneshot -> "
                        f"ok={ping_data['ok']} version={ping_data['version']} "
                        f"build_id={ping_data['build_id']} OK"
                    )
                else:
                    failures.append(
                        f"guest daemon --oneshot unexpected payload: {ping_data!r}"
                    )
    return failures


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the wayport Nuitka --mode=onefile single-file binary.",
    )
    parser.add_argument(
        "--output",
        "-o",
        default="dist/wayport",
        help="Output ELF binary path (default: dist/wayport)",
    )
    parser.add_argument(
        "--build-dir",
        default="build/nuitka",
        help="Working directory for staged sources and Nuitka output (default: build/nuitka)",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter providing Nuitka (default: sys.executable)",
    )
    parser.add_argument(
        "--skip-smoke-test",
        action="store_true",
        help="Skip post-build ELF smoke tests",
    )
    return parser.parse_args(argv)


def _resolve_repo_path(raw: str) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    output = _resolve_repo_path(str(args.output))
    build_dir = _resolve_repo_path(str(args.build_dir))

    build_id = compute_source_build_id()
    version = read_source_version()
    print(f"[build] wayport {version} source build id: {build_id}")

    env = dict(os.environ)
    if sys.platform.startswith("linux") and find_patchelf(env) is None:
        print(
            "[ERROR] `patchelf` is required for Nuitka on Linux but was not found "
            "on PATH or beside the Python interpreter. Install it with "
            "`pip install patchelf` (inside the venv) or `sudo apt install patchelf`.",
            file=sys.stderr,
        )
        return 1

    build_dir.mkdir(parents=True, exist_ok=True)
    staged_src_dir = stage_sources(SRC_PACKAGE_DIR, build_dir, build_id)
    entry_path = write_entrypoint(build_dir)
    print(f"[build] Staged sources: {staged_src_dir}")
    print(f"[build] Entry script:   {entry_path}")

    out_dir = build_dir / "out"
    env["PYTHONPATH"] = str(staged_src_dir)
    cmd = _build_nuitka_command(
        python_bin=str(args.python),
        version=version,
        out_dir=out_dir,
        entry_path=entry_path,
    )
    print(f"[build] Running: {shlex.join(cmd)}")
    try:
        proc = subprocess.run(cmd, cwd=str(build_dir), env=env, check=False)
    except OSError as exc:
        print(f"[ERROR] Failed to launch Nuitka: {exc}", file=sys.stderr)
        return 1
    if proc.returncode != 0:
        print(
            f"[ERROR] Nuitka build failed with exit code {proc.returncode}",
            file=sys.stderr,
        )
        return proc.returncode or 1

    built = _locate_built_binary(out_dir)
    if built is None:
        print(
            f"[ERROR] Nuitka completed but no ELF binary was found in {out_dir}",
            file=sys.stderr,
        )
        return 1
    _install_binary_atomically(built, output)
    size_mib = output.stat().st_size / (1024 * 1024)
    print(f"[OK] Compiled ELF binary: {output} ({size_mib:.2f} MiB)")

    if not args.skip_smoke_test:
        failures = run_smoke_tests(output, build_id=build_id, version=version)
        if failures:
            for failure in failures:
                print(f"[FAIL] smoke test: {failure}", file=sys.stderr)
            return 1
        print(f"[OK] Binary smoke tests passed (build {build_id})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
