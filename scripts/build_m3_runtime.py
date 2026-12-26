"""Build and self-check the M3 Rust embedded host (`nahida-runtime`)."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_MANIFEST = ROOT / "runtime" / "nahida-runtime" / "Cargo.toml"
SUPERVISOR_MANIFEST = ROOT / "runtime" / "Cargo.toml"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from nahida_bot.core.runtime_launcher import (  # noqa: E402
    build_runtime_env,
    probe_runtime_binary,
    runtime_binary_name,
)


def run_checks(env: dict[str, str]) -> None:
    """Run fmt, clippy and unit tests for the standalone manifest (locked)."""
    manifest = ["--manifest-path", str(RUNTIME_MANIFEST)]
    checks = [
        ["cargo", "fmt", *manifest, "--all", "--", "--check"],
        [
            "cargo",
            "clippy",
            *manifest,
            "--all-targets",
            "--locked",
            "--",
            "-D",
            "warnings",
        ],
        ["cargo", "test", *manifest, "--locked"],
    ]
    for cmd in checks:
        print(" ".join(cmd), flush=True)
        subprocess.run(cmd, cwd=ROOT, env=env, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--release",
        action="store_true",
        help="Build in release mode (default: debug).",
    )
    parser.add_argument(
        "--with-supervisor",
        action="store_true",
        help="Also build the matching M1 nahida-exec-supervisor binary.",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Disable Cargo network access during builds and checks.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Also run fmt, clippy and unit tests for the standalone manifest.",
    )
    args = parser.parse_args()

    if sys.platform not in {"linux", "win32"}:
        parser.error("M3 nahida-runtime targets Linux and Windows")

    env = build_runtime_env()

    if args.offline:
        env["CARGO_NET_OFFLINE"] = "true"

    profile = "release" if args.release else "debug"

    if args.with_supervisor:
        sup_cmd = [
            "cargo",
            "build",
            "--locked",
            "--manifest-path",
            str(SUPERVISOR_MANIFEST),
            "-p",
            "nahida-exec-supervisor",
        ]
        if args.release:
            sup_cmd.append("--release")
        subprocess.run(sup_cmd, cwd=ROOT, env=env, check=True)

    build_cmd = ["cargo", "build", "--locked", "--manifest-path", str(RUNTIME_MANIFEST)]
    if args.release:
        build_cmd.append("--release")
    subprocess.run(build_cmd, cwd=ROOT, env=env, check=True)

    target_dir = Path(
        env.get(
            "CARGO_TARGET_DIR",
            str(ROOT / "runtime" / "nahida-runtime" / "target"),
        )
    )
    if not target_dir.is_absolute():
        target_dir = ROOT / target_dir
    binary = target_dir / profile / runtime_binary_name()
    if not binary.is_file():
        raise SystemExit(f"Expected built binary not found: {binary}")

    ok, detail, report = probe_runtime_binary(binary, repo_root=ROOT)
    if not ok:
        raise SystemExit(f"nahida-runtime self-check failed: {detail}")

    print(f"Runtime: {binary}")
    print(f"Self-check: PASS ({detail})")
    if report is not None:
        print(f"sqlite-vec: {report.get('sqlite_vec_version')}")
    if args.check:
        run_checks(env)


if __name__ == "__main__":
    main()
