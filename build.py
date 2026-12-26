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

DEFAULT_ANDROID_SDK_FALLBACK = Path("/Volumes/gamedev/android/sdk")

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


def normalize_host_arch(raw_arch: str, host_os: str) -> str:
    arch = raw_arch.strip().lower()
    if arch in {"x86_64", "amd64", "x64"}:
        return "x64"
    if arch in {"aarch64", "arm64"}:
        return "arm64"
    if host_os == "windows" and arch == "x86":
        return "x64"
    raise SystemExit(f"Unsupported architecture: {raw_arch}")


def resolve_arch(target: str, host_os: str, arch_override: str | None) -> str:
    if target == "host":
        if arch_override:
            return normalize_host_arch(arch_override, host_os)
        if host_os == "windows":
            raw = os.environ.get("VSCMD_ARG_TGT_ARCH") or os.environ.get("PROCESSOR_ARCHITECTURE") or platform.machine()
        else:
            raw = platform.machine()
        return normalize_host_arch(raw, host_os)

    if target == "android":
        raw = (arch_override or "arm64").strip().lower()
        if raw in {"arm64", "aarch64", "arm64-v8a"}:
            return "arm64"
        if raw in {"x64", "x86_64", "amd64"}:
            return "x64"
        raise SystemExit(f"Unsupported Android architecture: {arch_override} (supported: arm64, x64)")

    if target == "ios":
        raw = (arch_override or "arm64").strip().lower()
        if raw in {"arm64", "aarch64"}:
            return "arm64"
        raise SystemExit(f"Unsupported iOS architecture: {arch_override} (supported: arm64)")

    if target == "iossim":
        raw = (arch_override or "arm64").strip().lower()
        if raw in {"arm64", "aarch64"}:
            return "arm64"
        if raw in {"x64", "x86_64", "amd64"}:
            return "x64"
        raise SystemExit(f"Unsupported iOS Simulator architecture: {arch_override} (supported: arm64, x64)")

    raise SystemExit(f"Unsupported target: {target}")


def resolve_mode(target: str, mode_override: str | None) -> str:
    if target in {"ios", "iossim"}:
        mode = mode_override or "static"
        if mode != "static":
            raise SystemExit(f"{target} supports static builds only (cannot use --mode {mode})")
        return "static"
    return mode_override or "all"


def resolve_target_platform(target: str, host_os: str) -> str:
    return host_os if target == "host" else target


def _version_sort_key(path: Path) -> tuple[tuple[int, str], ...]:
    parts: list[tuple[int, str]] = []
    for token in path.name.replace("-", ".").split("."):
        if token.isdigit():
            parts.append((int(token), ""))
        else:
            parts.append((-1, token))
    return tuple(parts)


def find_android_sdk() -> Path | None:
    for env_var in ("ODIN_ANDROID_SDK", "ANDROID_SDK_ROOT", "ANDROID_HOME"):
        value = os.environ.get(env_var, "").strip()
        if value:
            candidate = Path(value)
            if candidate.is_dir():
                return candidate
    if DEFAULT_ANDROID_SDK_FALLBACK.is_dir():
        return DEFAULT_ANDROID_SDK_FALLBACK
    return None


def find_android_ndk(dry_run: bool) -> Path:
    for env_var in ("ODIN_ANDROID_NDK", "ANDROID_NDK_HOME", "ANDROID_NDK_ROOT"):
        value = os.environ.get(env_var, "").strip()
        if value:
            candidate = Path(value)
            if candidate.is_dir():
                return candidate
            if not dry_run:
                raise SystemExit(f"{env_var} does not point to an existing directory: {candidate}")

    sdk = find_android_sdk()
    if sdk is not None:
        ndk_root = sdk / "ndk"
        if ndk_root.is_dir():
            candidates = [p for p in ndk_root.iterdir() if p.is_dir()]
            if candidates:
                candidates.sort(key=_version_sort_key, reverse=True)
                return candidates[0]

    if dry_run:
        return Path("<ANDROID_NDK>")
    raise SystemExit(
        "Android NDK not found. Set ODIN_ANDROID_NDK, ANDROID_NDK_HOME, ANDROID_NDK_ROOT, "
        "or install an NDK under ANDROID_SDK_ROOT/ndk."
    )


def find_android_llvm_ar(ndk_dir: Path, dry_run: bool) -> Path:
    if dry_run and str(ndk_dir) == "<ANDROID_NDK>":
        return ndk_dir / "toolchains" / "llvm" / "prebuilt" / "<host>" / "bin" / "llvm-ar"

    prebuilt_bins = sorted((ndk_dir / "toolchains" / "llvm" / "prebuilt").glob("*/bin"))
    exe_names = ("llvm-ar.exe", "llvm-ar") if os.name == "nt" else ("llvm-ar",)
    for bin_dir in prebuilt_bins:
        for exe_name in exe_names:
            candidate = bin_dir / exe_name
            if candidate.is_file():
                return candidate

    if dry_run:
        return ndk_dir / "toolchains" / "llvm" / "prebuilt" / "<host>" / "bin" / "llvm-ar"
    raise SystemExit(f"Could not find llvm-ar under {ndk_dir / 'toolchains' / 'llvm' / 'prebuilt'}")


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


def expected_artifacts(output_dir: Path, target_platform: str, mode: str) -> list[Path]:
    modes = ("shared", "static") if mode == "all" else (mode,)
    files: list[Path] = []
    for item in modes:
        if target_platform == "darwin":
            files.append(output_dir / ("libduckdb.dylib" if item == "shared" else "libduckdb_static.darwin.a"))
        elif target_platform == "linux":
            files.append(output_dir / ("libduckdb.so" if item == "shared" else "libduckdb_static.linux.a"))
        elif target_platform == "windows":
            if item == "shared":
                files.extend([output_dir / "duckdb.dll", output_dir / "duckdb_shared.lib"])
            else:
                files.append(output_dir / "duckdb.lib")
        elif target_platform == "android":
            files.append(output_dir / ("libduckdb.so" if item == "shared" else "libduckdb_static.android.a"))
        elif target_platform == "ios":
            files.append(output_dir / "libduckdb_static.ios.a")
        elif target_platform == "iossim":
            files.append(output_dir / "libduckdb_static.iossim.a")
        else:
            raise SystemExit(f"Unsupported target platform: {target_platform}")
    return files


def shared_copies(build_dir: Path, output_dir: Path, target_platform: str) -> list[tuple[Path, Path]]:
    if target_platform == "darwin":
        return [(build_dir / "src" / "libduckdb.dylib", output_dir / "libduckdb.dylib")]
    if target_platform in {"linux", "android"}:
        return [(build_dir / "src" / "libduckdb.so", output_dir / "libduckdb.so")]
    if target_platform == "windows":
        return [
            (build_dir / "src" / "Release" / "duckdb.lib", output_dir / "duckdb_shared.lib"),
            (build_dir / "src" / "Release" / "duckdb.dll", output_dir / "duckdb.dll"),
        ]
    raise SystemExit(f"Shared builds are not supported for target platform: {target_platform}")


def static_inputs(build_dir: Path, target_platform: str) -> tuple[list[Path], Path, Path]:
    if target_platform in {"darwin", "linux", "android", "ios", "iossim"}:
        inputs = [
            build_dir / "src" / "libduckdb_static.a",
            build_dir / "extension" / "libduckdb_generated_extension_loader.a",
            build_dir / "extension" / "core_functions" / "libcore_functions_extension.a",
        ]
        combined = build_dir / "libduckdb_static_combined.a"
        output_name = Path(f"libduckdb_static.{target_platform}.a")
        return inputs, combined, output_name
    if target_platform == "windows":
        inputs = [
            build_dir / "src" / "Release" / "duckdb_static.lib",
            build_dir / "extension" / "Release" / "duckdb_generated_extension_loader.lib",
            build_dir / "extension" / "core_functions" / "Release" / "core_functions_extension.lib",
        ]
        combined = build_dir / "duckdb_static_combined.lib"
        output_name = Path("duckdb.lib")
        return inputs, combined, output_name
    raise SystemExit(f"Unsupported target platform: {target_platform}")


def bundle_static_library(
    inputs: list[Path],
    combined: Path,
    target_platform: str,
    android_ndk: Path | None,
    dry_run: bool,
) -> None:
    if not dry_run:
        for path in inputs:
            if not path.is_file():
                raise SystemExit(f"Expected static build input missing: {path}")

    if target_platform == "darwin":
        run_cmd(["libtool", "-static", "-o", str(combined), *(str(p) for p in inputs)], dry_run=dry_run)
        return

    if target_platform in {"ios", "iossim"}:
        sdk = "iphoneos" if target_platform == "ios" else "iphonesimulator"
        run_cmd(
            ["xcrun", "--sdk", sdk, "libtool", "-static", "-o", str(combined), *(str(p) for p in inputs)],
            dry_run=dry_run,
        )
        return

    if target_platform == "windows":
        run_cmd(["lib.exe", f"/OUT:{combined}", *(str(p) for p in inputs)], dry_run=dry_run)
        return

    if target_platform in {"linux", "android"}:
        if target_platform == "android":
            assert android_ndk is not None
            ar_tool = str(find_android_llvm_ar(android_ndk, dry_run=dry_run))
        else:
            ar_tool = "ar"

        if dry_run:
            print(f"[dry-run] Extract {', '.join(str(p) for p in inputs)} with {ar_tool} -x into temp dir")
            print(f"[dry-run] {shlex.quote(ar_tool)} -rcs {shlex.quote(str(combined))} *.o")
            return
        if combined.exists():
            combined.unlink()
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp_dir = Path(tmp_name)
            for archive in inputs:
                run_cmd([ar_tool, "-x", str(archive)], cwd=tmp_dir)
            objects = sorted(str(p) for p in tmp_dir.glob("*.o"))
            if not objects:
                raise SystemExit(f"No object files extracted from static archives: {', '.join(str(p) for p in inputs)}")
            run_cmd([ar_tool, "-rcs", str(combined), *objects], cwd=tmp_dir)
        return

    raise SystemExit(f"Unsupported target platform: {target_platform}")


def copy_artifact(src: Path, dst: Path, dry_run: bool) -> None:
    if dry_run:
        print(f"[dry-run] copy {src} -> {dst}")
        return
    if not src.is_file():
        raise SystemExit(f"Expected build output missing: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def configure_command(
    source_dir: Path,
    build_dir: Path,
    target_platform: str,
    arch: str,
    android_ndk: Path | None,
    android_api: str,
    ios_min_os: str,
    dry_run: bool,
) -> list[str]:
    cmd = ["cmake", "-S", str(source_dir), "-B", str(build_dir), *COMMON_CMAKE_FLAGS]

    if target_platform == "windows":
        cmd.extend(["-A", arch])
    elif target_platform == "android":
        assert android_ndk is not None
        toolchain = android_ndk / "build" / "cmake" / "android.toolchain.cmake"
        if not dry_run and not toolchain.is_file():
            raise SystemExit(f"Android CMake toolchain file not found: {toolchain}")
        abi = "arm64-v8a" if arch == "arm64" else "x86_64"
        cmd.extend(
            [
                f"-DCMAKE_TOOLCHAIN_FILE={toolchain}",
                f"-DANDROID_ABI={abi}",
                f"-DANDROID_PLATFORM=android-{android_api}",
            ]
        )
    elif target_platform in {"ios", "iossim"}:
        sdk = "iphoneos" if target_platform == "ios" else "iphonesimulator"
        osx_arch = "arm64" if arch == "arm64" else "x86_64"
        cmd.extend(
            [
                "-DCMAKE_SYSTEM_NAME=iOS",
                f"-DCMAKE_OSX_SYSROOT={sdk}",
                f"-DCMAKE_OSX_ARCHITECTURES={osx_arch}",
                f"-DCMAKE_OSX_DEPLOYMENT_TARGET={ios_min_os}",
            ]
        )

    return cmd


def build_variant(
    base_dir: Path,
    source_dir: Path,
    output_dir: Path,
    target_platform: str,
    arch: str,
    mode: str,
    jobs: int,
    android_ndk: Path | None,
    android_api: str,
    ios_min_os: str,
    dry_run: bool,
) -> None:
    build_dir = base_dir / f"build_{mode}_{target_platform}_{arch}"

    cmd = configure_command(
        source_dir,
        build_dir,
        target_platform,
        arch,
        android_ndk,
        android_api,
        ios_min_os,
        dry_run=dry_run,
    )

    print(f"Configuring {mode} build in {build_dir.name}...")
    run_cmd(cmd, dry_run=dry_run)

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
        for src, dst in shared_copies(build_dir, output_dir, target_platform):
            copy_artifact(src, dst, dry_run=dry_run)
    else:
        inputs, combined, output_name = static_inputs(build_dir, target_platform)
        bundle_static_library(inputs, combined, target_platform, android_ndk, dry_run=dry_run)
        copy_artifact(combined, output_dir / output_name, dry_run=dry_run)


def verify_artifacts(output_dir: Path, target_platform: str, mode: str) -> None:
    artifacts = expected_artifacts(output_dir, target_platform, mode)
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
        "--target",
        choices=("host", "android", "ios", "iossim"),
        default="host",
        help="Target platform (default: host).",
    )
    parser.add_argument(
        "--mode",
        choices=("all", "shared", "static"),
        default=None,
        help="Build mode (default: all for host/android, static for ios/iossim).",
    )
    parser.add_argument(
        "--arch",
        default=None,
        help="Target architecture override (host: auto; android/iossim: arm64 or x64; ios: arm64).",
    )
    parser.add_argument(
        "--android-api",
        default=os.environ.get("ANDROID_API", "34"),
        help="Android API level (default: ANDROID_API env var or 34).",
    )
    parser.add_argument(
        "--ios-min-os",
        default=os.environ.get("IOS_MIN_OS") or os.environ.get("IOS_SIM_MIN") or "18.0",
        help="Minimum iOS / iOS Simulator deployment target (default: IOS_MIN_OS/IOS_SIM_MIN or 18.0).",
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
    target_platform = resolve_target_platform(args.target, host_os)
    arch = resolve_arch(args.target, host_os, args.arch)
    mode = resolve_mode(args.target, args.mode)
    output_dir = base_dir / f"{target_platform}_{arch}"

    if args.verify_only:
        verify_artifacts(output_dir, target_platform, mode)
        return 0

    if target_platform in {"ios", "iossim"} and host_os != "darwin":
        raise SystemExit(f"Building {target_platform} requires macOS (current host: {host_os})")

    android_ndk = find_android_ndk(dry_run=args.dry_run) if target_platform == "android" else None

    source_dir = base_dir / "duckdb"
    ensure_upstream_source(source_dir, UPSTREAM_REMOTE, UPSTREAM_REVISION, dry_run=args.dry_run)
    generate_bindings(base_dir, dry_run=args.dry_run)

    modes = ("shared", "static") if mode == "all" else (mode,)
    for variant in modes:
        build_variant(
            base_dir,
            source_dir,
            output_dir,
            target_platform,
            arch,
            variant,
            args.jobs,
            android_ndk,
            args.android_api,
            args.ios_min_os,
            dry_run=args.dry_run,
        )

    if args.dry_run:
        for path in expected_artifacts(output_dir, target_platform, mode):
            print(f"[dry-run] Verify {path}")
        return 0

    verify_artifacts(output_dir, target_platform, mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
