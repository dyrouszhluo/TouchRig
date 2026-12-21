#!/usr/bin/env python3
"""Build v1 compile-condition diagnostic tool (P02).

Distinguishes build-time conditional compilation stripping from runtime
no-device failures, supports isolated AppLoopDebug restoration builds,
and verifies that standard Release builds contain no probe symbols.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

SWIFT_SIM_RE = re.compile(r"^\s*#(?:el)?if\b.*targetEnvironment\s*\(\s*simulator\s*\)")
OBJC_SIM_RE = re.compile(r"^\s*#(?:el)?if(?:def)?\b.*\bTARGET_OS_SIMULATOR\b")
VALID_CONFIGS = ("Debug", "Release", "AppLoopDebug")
VALID_SDKS = ("iphonesimulator", "iphoneos")
MACHO_PLATFORM_MAP = {
    "1": "MACOS",
    "2": "IOS",
    "7": "IOSSIMULATOR",
    "MACOS": "MACOS",
    "IOS": "IOS",
    "IOSSIMULATOR": "IOSSIMULATOR",
}


def _run(cmd: List[str]) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def load_manifest(project_dir: Path) -> Dict[str, Any]:
    manifest_path = project_dir / "project.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing project.json in {project_dir}")
    with manifest_path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def scan_sources(project_dir: Path, manifest: Dict[str, Any]) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    swift_files = manifest.get("sources", [])
    objc_files = manifest.get("objcSources", [])

    for rel in swift_files:
        path = project_dir / rel
        if not path.is_file():
            continue
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if SWIFT_SIM_RE.search(line):
                findings.append(
                    {
                        "file": rel,
                        "line": idx,
                        "language": "swift",
                        "condition": line.strip(),
                        "kind": "simulator-compile-guard",
                        "recommendation": (
                            "Keep standard Debug/Release guard; gate only the selected capture "
                            "entry behind an explicit AppLoopDebug opt-in flag instead of "
                            "deleting all simulator checks."
                        ),
                    }
                )

    for rel in objc_files:
        path = project_dir / rel
        if not path.is_file():
            continue
        for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if OBJC_SIM_RE.search(line):
                findings.append(
                    {
                        "file": rel,
                        "line": idx,
                        "language": "objc",
                        "condition": line.strip(),
                        "kind": "simulator-compile-guard",
                        "recommendation": (
                            "Review TARGET_OS_SIMULATOR guard; some branches protect "
                            "device-only APIs that cannot link on simulator."
                        ),
                    }
                )

    return findings


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def inspect_binary(
    artifact_path: Path, expected_symbols: List[str], probe_prefix: str
) -> Dict[str, Any]:
    lipo_out = _run(["lipo", "-info", str(artifact_path)]).stdout.strip()
    archs = lipo_out.split(":")[-1].strip().split()

    otool_out = _run(["otool", "-l", str(artifact_path)]).stdout
    binary_platform = "UNKNOWN"
    for line in otool_out.splitlines():
        stripped = line.strip()
        if stripped.startswith("platform "):
            raw_platform = stripped.split()[1]
            binary_platform = MACHO_PLATFORM_MAP.get(raw_platform, raw_platform)
            break

    nm_out = _run(["nm", "-gU", str(artifact_path)]).stdout
    defined_symbols = set()
    for line in nm_out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3:
            sym = parts[-1]
            defined_symbols.add(sym)
            if sym.startswith("_"):
                defined_symbols.add(sym[1:])

    present_symbols = [s for s in expected_symbols if s in defined_symbols]
    missing_symbols = [s for s in expected_symbols if s not in defined_symbols]
    probe_symbols = sorted(
        {
            s.lstrip("_")
            for s in defined_symbols
            if probe_prefix and s.lstrip("_").startswith(probe_prefix)
        }
    )

    return {
        "sha256": _sha256_file(artifact_path),
        "binaryPlatform": binary_platform,
        "binaryArchs": archs,
        "presentSymbols": present_symbols,
        "missingSymbols": missing_symbols,
        "probeSymbolsPresent": probe_symbols,
    }


def _target_triple(sdk: str, arch: str) -> str:
    if sdk == "iphonesimulator":
        return f"{arch}-apple-ios17.0-simulator"
    return f"{arch}-apple-ios17.0"


def build_v1(
    project_dir: Path,
    configuration: str = "Debug",
    sdk: str = "iphonesimulator",
    arch: str = "arm64",
    out_dir: Optional[Path] = None,
    module_cache_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    if configuration not in VALID_CONFIGS:
        raise ValueError(f"Unsupported configuration: {configuration}")
    if sdk not in VALID_SDKS:
        raise ValueError(f"Unsupported sdk: {sdk}")

    project_dir = project_dir.resolve()
    manifest = load_manifest(project_dir)
    source_findings = scan_sources(project_dir, manifest)

    isolated = configuration == "AppLoopDebug"
    owns_tmp = out_dir is None
    build_root = (
        Path(tempfile.mkdtemp(prefix="apploop-p02-", dir="/tmp"))
        if owns_tmp
        else out_dir.resolve()
    )
    build_root.mkdir(parents=True, exist_ok=True)
    module_cache = (
        module_cache_dir.resolve() if module_cache_dir is not None else build_root / "ModuleCache"
    )
    module_cache.mkdir(parents=True, exist_ok=True)

    target_name = manifest["target"]
    triple = _target_triple(sdk, arch)
    artifact_name = f"lib{target_name}_{configuration}_{sdk}_{arch}.dylib"
    artifact_path = build_root / artifact_name

    # Compile Obj-C sources if present
    obj_files: List[str] = []
    for rel in manifest.get("objcSources", []):
        src_path = project_dir / rel
        obj_path = build_root / f"{Path(rel).stem}.o"
        clang_cmd = [
            "xcrun",
            "--sdk",
            sdk,
            "clang",
            "-target",
            triple,
            f"-fmodules-cache-path={module_cache}",
            "-c",
            str(src_path),
            "-o",
            str(obj_path),
        ]
        if configuration == "Release":
            clang_cmd.append("-O2")
        if isolated:
            clang_cmd.append("-DAPPLOOP_SIMULATOR_BRIDGE=1")
        _run(clang_cmd)
        obj_files.append(str(obj_path))

    # Compile Swift sources (+ probeSources ONLY in isolated AppLoopDebug)
    swift_sources = [str(project_dir / rel) for rel in manifest.get("sources", [])]
    if isolated:
        swift_sources.extend(
            str(project_dir / rel) for rel in manifest.get("probeSources", [])
        )

    swift_cmd = [
        "xcrun",
        "--sdk",
        sdk,
        "swiftc",
        "-target",
        triple,
        "-module-cache-path",
        str(module_cache),
        "-emit-library",
        "-module-name",
        target_name,
        "-o",
        str(artifact_path),
    ]
    if configuration == "Release":
        swift_cmd.append("-O")
    else:
        swift_cmd.append("-Onone")
    if isolated:
        swift_cmd.extend(["-D", "APPLOOP_SIMULATOR_BRIDGE"])

    for fw in manifest.get("frameworks", []):
        swift_cmd.extend(["-framework", fw])

    swift_cmd.extend(swift_sources)
    swift_cmd.extend(obj_files)
    _run(swift_cmd)

    expected_symbols = manifest.get("expectedEntrySymbols", [])
    probe_prefix = manifest.get("probeSymbolPrefix", "apploop_probe_")
    bin_info = inspect_binary(artifact_path, expected_symbols, probe_prefix)

    # Classify failure layer
    recommendations: List[str] = []
    if isolated and not bin_info["missingSymbols"] and bin_info["probeSymbolsPresent"]:
        failure_layer = "restored-in-isolated-build"
        recommendations.append(
            "Entry symbol restored in isolated AppLoopDebug build with simulator bridge."
        )
    elif bin_info["missingSymbols"] and source_findings:
        failure_layer = "build-time-compiled-out"
        recommendations.append(
            "Target entry symbol is compiled out on simulator. Build with isolated "
            "AppLoopDebug configuration to restore the call without modifying Release."
        )
    elif bin_info["missingSymbols"]:
        failure_layer = "build-time-missing-symbol"
        recommendations.append(
            "Target entry symbol is missing from binary with no detected simulator guard."
        )
    elif sdk == "iphonesimulator":
        failure_layer = "runtime-no-device"
        recommendations.append(
            "Target entry symbol is present in simulator binary; failure occurs at runtime "
            "due to missing simulator capture device, not compile-time stripping."
        )
    else:
        failure_layer = "ok"

    return {
        "contract": "build.v1",
        "project": manifest["name"],
        "target": target_name,
        "platform": sdk,
        "arch": arch,
        "artifact": {
            "name": artifact_name,
            "sha256": bin_info["sha256"],
            "configuration": configuration,
            "isolated": isolated,
        },
        "diagnostics": {
            "failureLayer": failure_layer,
            "binaryPlatform": bin_info["binaryPlatform"],
            "binaryArchs": bin_info["binaryArchs"],
            "presentSymbols": bin_info["presentSymbols"],
            "missingSymbols": bin_info["missingSymbols"],
            "probeSymbolsPresent": bin_info["probeSymbolsPresent"],
            "sourceFindings": source_findings,
            "recommendations": recommendations,
        },
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build v1 compile-condition diagnostic (P02)")
    parser.add_argument("--project", required=True, help="Path to fixture project directory")
    parser.add_argument(
        "--configuration", default="Debug", choices=VALID_CONFIGS, help="Build configuration"
    )
    parser.add_argument("--sdk", default="iphonesimulator", choices=VALID_SDKS, help="Target SDK")
    parser.add_argument("--arch", default="arm64", help="Target architecture")
    parser.add_argument("--out-dir", default=None, help="Optional output directory for artifacts")
    args = parser.parse_args(argv)

    result = build_v1(
        project_dir=Path(args.project),
        configuration=args.configuration,
        sdk=args.sdk,
        arch=args.arch,
        out_dir=Path(args.out_dir) if args.out_dir else None,
    )
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
