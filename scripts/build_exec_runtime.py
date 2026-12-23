"""Build the matching M1 supervisor and M2a wheel for the current interpreter."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime"


def run(*args: str | Path) -> None:
    subprocess.run(args, cwd=ROOT, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--install",
        action="store_true",
        help="Install the built wheel into the current virtual environment",
    )
    args = parser.parse_args()
    if sys.platform not in {"linux", "win32"}:
        parser.error("Supported targets are Linux and Windows")
    if args.install and sys.prefix == sys.base_prefix:
        parser.error("--install requires a virtual environment")
    target = Path(os.environ.get("CARGO_TARGET_DIR", RUNTIME / "target"))
    if not target.is_absolute():
        target = ROOT / target
    run(
        "cargo",
        "build",
        "--locked",
        "--release",
        "--manifest-path",
        RUNTIME / "Cargo.toml",
        "-p",
        "nahida-exec-supervisor",
    )
    binary = (
        target
        / "release"
        / (
            "nahida-exec-supervisor.exe"
            if sys.platform == "win32"
            else "nahida-exec-supervisor"
        )
    )
    run(binary, "--self-check")
    wheels = target / "wheels"
    wheels.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=wheels) as temp:
        run(
            "uvx",
            "--from",
            "maturin==1.17.0",
            "maturin",
            "build",
            "--release",
            "--locked",
            "--manifest-path",
            RUNTIME / "python" / "Cargo.toml",
            "--interpreter",
            sys.executable,
            "--out",
            temp,
        )
        (built,) = Path(temp).glob("nahida_exec_native-*.whl")
        wheel = wheels / built.name
        shutil.copy2(built, wheel)
    if args.install:
        run(
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--no-deps",
            "--reinstall",
            wheel,
        )
        run(
            sys.executable,
            "-I",
            "-c",
            "import nahida_exec_native as m; assert m.API_VERSION == 1; print(m.__file__)",
        )
    print(f"Wheel: {wheel}")
    print(f"Supervisor: {binary}")


if __name__ == "__main__":
    main()
