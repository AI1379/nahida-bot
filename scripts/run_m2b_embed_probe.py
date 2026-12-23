"""Build and run the isolated M2b Rust-embedding-CPython probe against this venv."""

from __future__ import annotations

import argparse
import os
import site
import subprocess
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EMBED_MANIFEST = ROOT / "runtime" / "embed-probe" / "Cargo.toml"


def _embed_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYO3_PYTHON"] = sys.executable
    env["PYTHONHOME"] = sys.base_prefix
    if sys.platform == "win32":
        dll_dirs = [
            sys.base_prefix,
            str(Path(sys.base_prefix) / "DLLs"),
            str(Path(sys.executable).parent),
        ]
        env["PATH"] = os.pathsep.join(dll_dirs + [env.get("PATH", "")])
    else:
        libdir = sysconfig.get_config_var("LIBDIR")
        lib_dirs = [d for d in (libdir, str(Path(sys.base_prefix) / "lib")) if d]
        existing = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = os.pathsep.join(
            lib_dirs + ([existing] if existing else [])
        )
    return env


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--release",
        action="store_true",
        help="Build and run the probe in release mode",
    )
    args = parser.parse_args()
    if sys.platform not in {"linux", "win32"}:
        parser.error("M2b embedding probe targets Linux and Windows")

    env = _embed_env()
    build_cmd = ["cargo", "build", "--manifest-path", str(EMBED_MANIFEST)]
    if args.release:
        build_cmd.append("--release")
    subprocess.run(build_cmd, cwd=ROOT, env=env, check=True)

    profile = "release" if args.release else "debug"
    binary_name = (
        "nahida-embed-probe.exe" if sys.platform == "win32" else "nahida-embed-probe"
    )
    target_dir = Path(
        env.get("CARGO_TARGET_DIR", str(ROOT / "runtime" / "embed-probe" / "target"))
    )
    if not target_dir.is_absolute():
        target_dir = ROOT / target_dir
    binary = target_dir / profile / binary_name

    supervisor_name = (
        "nahida-exec-supervisor.exe"
        if sys.platform == "win32"
        else "nahida-exec-supervisor"
    )
    supervisor = target_dir / "release" / supervisor_name
    if not supervisor.is_file():
        supervisor = ROOT / "runtime" / "target" / "release" / supervisor_name

    run_cmd = [
        str(binary),
        "--repo-root",
        str(ROOT),
        "--python-exe",
        sys.executable,
    ]
    for path in site.getsitepackages():
        if Path(path).exists():
            run_cmd.extend(["--site-packages", path])
    if supervisor.is_file():
        run_cmd.extend(["--supervisor", str(supervisor)])

    subprocess.run(run_cmd, cwd=ROOT, env=env, check=True)


if __name__ == "__main__":
    main()
