#!/usr/bin/env python3
"""Build DuckDB native libraries for odin-duckdb."""

from __future__ import annotations

import argparse
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

UPSTREAM_REMOTE = "https://github.com/duckdb/duckdb.git"
UPSTREAM_REVISION = "71f0c7a0bf10f60087b7bd42f524ae556c5a1967"

COMMON_CMAKE_FLAGS = [
    "-DCMAKE_BUILD_TYPE=Release",
    "-DBUILD_SHELL=OFF",
    "-DBUILD_UNITTESTS=OFF",
    "-DENABLE_UNITTEST_CPP_TESTS=OFF",
    "-DBUILD_BENCHMARKS=OFF",
    "-DDISABLE_BUILTIN_EXTENSIONS=ON",
]


def format_cmd(cmd: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in cmd)


def run_cmd(
    cmd: list[str],
    cwd: Path | None = None,
    capture: bool = False,
    dry_run: bool = False,
) -> subprocess.CompletedProcess[str]:
    if dry_run:
        prefix = f"[dry-run] (cwd={cwd}) " if cwd is not None else "[dry-run] "
        print(f"{prefix}{format_cmd(cmd)}")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            check=True,
            text=True,
            capture_output=capture,
        )
    except FileNotFoundError as exc:
        raise SystemExit(f"Required executable not found: {cmd[0]}") from exc
    except subprocess.CalledProcessError as exc:
        details = ""
        if capture:
            stderr = (exc.stderr or "").strip()
            stdout = (exc.stdout or "").strip()
            details = f"\n{stderr or stdout}" if (stderr or stdout) else ""
        raise SystemExit(f"Command failed ({exc.returncode}): {format_cmd(cmd)}{details}") from exc


def detect_os() -> str:
    system = platform.system().lower()
    if system == "darwin":
        return "darwin"
    if system == "linux":
        return "linux"
    if system == "windows":
        return "windows"
    raise SystemExit(f"Unsupported host OS: {platform.system()}")


def normalize_arch(raw_arch: str, host_os: str) -> str:
    arch = raw_arch.strip().lower()
    if arch in {"x86_64", "amd64", "x64"}:
        return "x64"
    if arch in {"aarch64", "arm64"}:
        return "arm64"
    if host_os == "windows" and arch == "x86":
        return "x64"
    raise SystemExit(f"Unsupported architecture: {raw_arch}")


def detect_arch(host_os: str, arch_override: str | None) -> str:
    if arch_override:
        return normalize_arch(arch_override, host_os)
    if host_os == "windows":
        raw = os.environ.get("VSCMD_ARG_TGT_ARCH") or os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine()
    else:
        raw = platform.machine()
    return normalize_arch(raw, host_os)


def git_stdout(repo_dir: Path, *args: str) -> str:
    result = run_cmd(["git", "-C", str(repo_dir), *args], capture=True)
    return result.stdout.strip()


def ensure_upstream_source(source_dir: Path, remote: str, revision: str, dry_run: bool) -> None:
    if dry_run:
        if source_dir.exists():
            print(f"[dry-run] Verify clean git checkout at {source_dir} and checkout {revision}")
        else:
            run_cmd(["git", "clone", "--depth=1", "--no-tags", remote, str(source_dir)], dry_run=True)
            run_cmd(["git", "-C", str(source_dir), "fetch", "--depth=1", "origin", revision], dry_run=True)
            run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", "FETCH_HEAD"], dry_run=True)
        return

    if source_dir.exists():
        if not (source_dir / ".git").exists():
            raise SystemExit(f"Upstream source directory exists but is not a git repository: {source_dir}")
        status = git_stdout(source_dir, "status", "--porcelain")
        if status:
            raise SystemExit(
                f"Upstream source directory has uncommitted changes: {source_dir}\n"
                "Clean or remove it before rebuilding."
            )
        head = git_stdout(source_dir, "rev-parse", "HEAD")
        if head != revision:
            print(f"Updating {source_dir.name} to {revision}...")
            has_local = (
                subprocess.run(
                    ["git", "-C", str(source_dir), "rev-parse", "--verify", f"{revision}^{{commit}}"],
                    check=False,
                    text=True,
                    capture_output=True,
                ).returncode
                == 0
            )
            if has_local:
                run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", revision])
            else:
                run_cmd(["git", "-C", str(source_dir), "fetch", "--depth=1", "origin", revision])
                run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", "FETCH_HEAD"])
        return

    print(f"Cloning {remote} into {source_dir}...")
    run_cmd(["git", "clone", "--depth=1", "--no-tags", remote, str(source_dir)])
    head = git_stdout(source_dir, "rev-parse", "HEAD")
    if head != revision:
        run_cmd(["git", "-C", str(source_dir), "fetch", "--depth=1", "origin", revision])
        run_cmd(["git", "-C", str(source_dir), "checkout", "--detach", "FETCH_HEAD"])


def generate_bindings(base_dir: Path, dry_run: bool) -> None:
    script = base_dir / "generate_bindings.py"
    print(f"Generating bindings via {script.name}...")
    run_cmd([sys.executable, str(script)], dry_run=dry_run)


def expected_artifacts(output_dir: Path, host_os: str, mode: str) -> list[Path]:
    modes = ("shared", "static") if mode == "all" else (mode,)
    files: list[Path] = []
    for item in modes:
        if host_os == "darwin":
            if item == "shared":
                files.append(output_dir / "libduckdb.dylib")
            else:
                files.append(output_dir / "libduckdb_static.darwin.a")
        elif host_os == "linux":
            if item == "shared":
                files.append(output_dir / "libduckdb.so")
            else:
                files.append(output_dir / "libduckdb_static.linux.a")
        elif host_os == "windows":
            if item == "shared":
                files.extend([output_dir / "duckdb.dll", output_dir / "duckdb_shared.lib"])
            else:
                files.append(output_dir / "duckdb.lib")
    return files


def shared_copies(build_dir: Path, output_dir: Path, host_os: str) -> list[tuple[Path, Path]]:
    if host_os == "darwin":
        return [(build_dir / "src" / "libduckdb.dylib", output_dir / "libduckdb.dylib")]
    if host_os == "linux":
        return [(build_dir / "src" / "libduckdb.so", output_dir / "libduckdb.so")]
    if host_os == "windows":
        return [
            (build_dir / "src" / "Release" / "duckdb.lib", output_dir / "duckdb_shared.lib"),
            (build_dir / "src" / "Release" / "duckdb.dll", output_dir / "duckdb.dll"),
        ]
    raise SystemExit(f"Unsupported host OS: {host_os}")


def static_inputs(build_dir: Path, host_os: str) -> tuple[list[Path], Path, Path]:
    if host_os in {"darwin", "linux"}:
        inputs = [
            build_dir / "src" / "libduckdb_static.a",
            build_dir / "extension" / "libduckdb_generated_extension_loader.a",
            build_dir / "extension" / "core_functions" / "libcore_functions_extension.a",
        ]
        combined = build_dir / "libduckdb_static_combined.a"
        output_name = Path("libduckdb_static.darwin.a" if host_os == "darwin" else "libduckdb_static.linux.a")
        return inputs, combined, output_name
    if host_os == "windows":
        inputs = [
            build_dir / "src" / "Release" / "duckdb_static.lib",
            build_dir / "extension" / "Release" / "duckdb_generated_extension_loader.lib",
            build_dir / "extension" / "core_functions" / "Release" / "core_functions_extension.lib",
        ]
        combined = build_dir / "duckdb_static_combined.lib"
        output_name = Path("duckdb.lib")
        return inputs, combined, output_name
    raise SystemExit(f"Unsupported host OS: {host_os}")


def bundle_static_library(
    inputs: list[Path],
    combined: Path,
    host_os: str,
    dry_run: bool,
) -> None:
    if not dry_run:
        for path in inputs:
            if not path.is_file():
                raise SystemExit(f"Expected static build input missing: {path}")

    if host_os == "darwin":
        run_cmd(["libtool", "-static", "-o", str(combined), *(str(p) for p in inputs)], dry_run=dry_run)
        return

    if host_os == "windows":
        run_cmd(["lib.exe", f"/OUT:{combined}", *(str(p) for p in inputs)], dry_run=dry_run)
        return

    if host_os == "linux":
        if dry_run:
            print(f"[dry-run] Extract {', '.join(str(p) for p in inputs)} with ar -x into temp dir")
            print(f"[dry-run] ar -rcs {shlex.quote(str(combined))} *.o")
            return
        if combined.exists():
            combined.unlink()
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp_dir = Path(tmp_name)
            for archive in inputs:
                run_cmd(["ar", "-x", str(archive)], cwd=tmp_dir)
            objects = sorted(str(p) for p in tmp_dir.glob("*.o"))
            if not objects:
                raise SystemExit(f"No object files extracted from static archives: {', '.join(str(p) for p in inputs)}")
            run_cmd(["ar", "-rcs", str(combined), *objects], cwd=tmp_dir)
        return

    raise SystemExit(f"Unsupported host OS: {host_os}")


def copy_artifact(src: Path, dst: Path, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] copy {src} -> {dst}")
        return
    if not src.is_file():
        raise SystemExit(f"Expected build output missing: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def build_variant(
    base_dir: Path,
    source_dir: Path,
    output_dir: Path,
    host_os: str,
    arch: str,
    mode: str,
    jobs: int,
    dry_run: bool,
) -> None:
    build_dir = base_dir / f"build_{mode}_{host_os}_{arch}"

    configure_cmd = ["cmake", "-S", str(source_dir), "-B", str(build_dir), *COMMON_CMAKE_FLAGS]
    if host_os == "windows":
        configure_cmd.extend(["-A", arch])

    print(f"Configuring {mode} build in {build_dir.name}...")
    run_cmd(configure_cmd, dry_run=dry_run)

    if mode == "shared":
        targets = ["duckdb"]
    else:
        targets = ["duckdb_static", "duckdb_generated_extension_loader", "core_functions_extension"]

    build_cmd = [
        "cmake",
        "--build",
        str(build_dir),
        "--target",
        *targets,
        "--config",
        "Release",
        "--parallel",
        str(jobs),
    ]
    print(f"Building {mode} library ({jobs} jobs)...")
    run_cmd(build_cmd, dry_run=dry_run)

    if mode == "shared":
        for src, dst in shared_copies(build_dir, output_dir, host_os):
            copy_artifact(src, dst, dry_run=dry_run)
    else:
        inputs, combined, output_name = static_inputs(build_dir, host_os)
        bundle_static_library(inputs, combined, host_os, dry_run=dry_run)
        copy_artifact(combined, output_dir / output_name, dry_run=dry_run)


def verify_artifacts(output_dir: Path, host_os: str, mode: str) -> None:
    artifacts = expected_artifacts(output_dir, host_os, mode)
    missing_or_empty: list[Path] = []
    for path in artifacts:
        if not path.is_file() or path.stat().st_size == 0:
            missing_or_empty.append(path)
    if missing_or_empty:
        formatted = "\n".join(f"  - {path}" for path in missing_or_empty)
        raise SystemExit(f"Missing or empty artifacts:\n{formatted}")
    for path in artifacts:
        print(f"Verified {path} ({path.stat().st_size} bytes)")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build DuckDB native libraries for odin-duckdb.")
    parser.add_argument(
        "--mode",
        choices=("all", "shared", "static"),
        default="all",
        help="Build mode to run or verify (default: all).",
    )
    parser.add_argument(
        "--arch",
        default=None,
        help="Target architecture override (x64 or arm64; auto-detected by default).",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        help="Number of parallel build jobs (default: CPU count).",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="Verify expected artifacts exist and are non-empty without building.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned build commands without modifying files or running tools.",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    base_dir = Path(__file__).resolve().parent
    host_os = detect_os()
    arch = detect_arch(host_os, args.arch)
    output_dir = base_dir / f"{host_os}_{arch}"

    if args.verify_only:
        verify_artifacts(output_dir, host_os, args.mode)
        return 0

    source_dir = base_dir / "duckdb"
    ensure_upstream_source(source_dir, UPSTREAM_REMOTE, UPSTREAM_REVISION, dry_run=args.dry_run)
    generate_bindings(base_dir, dry_run=args.dry_run)

    modes = ("shared", "static") if args.mode == "all" else (args.mode,)
    for mode in modes:
        build_variant(base_dir, source_dir, output_dir, host_os, arch, mode, args.jobs, dry_run=args.dry_run)

    if args.dry_run:
        for path in expected_artifacts(output_dir, host_os, args.mode):
            print(f"[dry-run] Verify {path}")
        return 0

    verify_artifacts(output_dir, host_os, args.mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
