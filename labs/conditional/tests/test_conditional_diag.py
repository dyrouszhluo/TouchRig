#!/usr/bin/env python3
"""Unit tests for P02 Build v1 compile-condition diagnostics."""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

LAB_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB_ROOT))

import conditional_diag  # noqa: E402

FIXTURE_COMPILED_OUT = LAB_ROOT / "fixtures" / "compiled_out"
FIXTURE_RUNTIME_NO_DEVICE = LAB_ROOT / "fixtures" / "runtime_no_device"


class TestConditionalDiag(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module_cache = Path(tempfile.mkdtemp(prefix="apploop-p02-modcache-", dir="/tmp"))

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.module_cache, ignore_errors=True)

    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="apploop-p02-test-", dir="/tmp"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_compiled_out_debug_identifies_build_time_layer(self) -> None:
        res = conditional_diag.build_v1(
            project_dir=FIXTURE_COMPILED_OUT,
            configuration="Debug",
            sdk="iphonesimulator",
            arch="arm64",
            out_dir=self.tmp_dir / "compiled_out_debug",
            module_cache_dir=self.module_cache,
        )
        self.assertEqual(res["contract"], "build.v1")
        self.assertEqual(res["platform"], "iphonesimulator")
        self.assertEqual(res["arch"], "arm64")
        self.assertFalse(res["artifact"]["isolated"])

        diag = res["diagnostics"]
        self.assertEqual(diag["failureLayer"], "build-time-compiled-out")
        self.assertEqual(diag["missingSymbols"], ["apploop_target_start_capture"])
        self.assertEqual(diag["presentSymbols"], [])
        self.assertEqual(diag["probeSymbolsPresent"], [])
        self.assertEqual(diag["binaryPlatform"], "IOSSIMULATOR")
        self.assertIn("arm64", diag["binaryArchs"])

        languages = {f["language"] for f in diag["sourceFindings"]}
        self.assertEqual(languages, {"swift", "objc"})

    def test_compiled_out_isolated_apploop_debug_restores_call(self) -> None:
        res = conditional_diag.build_v1(
            project_dir=FIXTURE_COMPILED_OUT,
            configuration="AppLoopDebug",
            sdk="iphonesimulator",
            arch="arm64",
            out_dir=self.tmp_dir / "compiled_out_isolated",
            module_cache_dir=self.module_cache,
        )
        self.assertTrue(res["artifact"]["isolated"])
        diag = res["diagnostics"]
        self.assertEqual(diag["failureLayer"], "restored-in-isolated-build")
        self.assertEqual(diag["presentSymbols"], ["apploop_target_start_capture"])
        self.assertEqual(diag["missingSymbols"], [])
        self.assertEqual(diag["probeSymbolsPresent"], ["apploop_probe_capture_restored"])
        self.assertEqual(diag["binaryPlatform"], "IOSSIMULATOR")

    def test_standard_release_contains_no_probe_symbols(self) -> None:
        sim_rel = conditional_diag.build_v1(
            project_dir=FIXTURE_COMPILED_OUT,
            configuration="Release",
            sdk="iphonesimulator",
            arch="arm64",
            out_dir=self.tmp_dir / "compiled_out_sim_release",
            module_cache_dir=self.module_cache,
        )
        self.assertFalse(sim_rel["artifact"]["isolated"])
        self.assertEqual(sim_rel["diagnostics"]["probeSymbolsPresent"], [])

        ios_rel = conditional_diag.build_v1(
            project_dir=FIXTURE_COMPILED_OUT,
            configuration="Release",
            sdk="iphoneos",
            arch="arm64",
            out_dir=self.tmp_dir / "compiled_out_ios_release",
            module_cache_dir=self.module_cache,
        )
        self.assertFalse(ios_rel["artifact"]["isolated"])
        self.assertEqual(ios_rel["diagnostics"]["failureLayer"], "ok")
        self.assertEqual(ios_rel["diagnostics"]["presentSymbols"], ["apploop_target_start_capture"])
        self.assertEqual(ios_rel["diagnostics"]["probeSymbolsPresent"], [])
        self.assertEqual(ios_rel["diagnostics"]["binaryPlatform"], "IOS")

    def test_runtime_no_device_distinguished_from_compile_stripping(self) -> None:
        res = conditional_diag.build_v1(
            project_dir=FIXTURE_RUNTIME_NO_DEVICE,
            configuration="Debug",
            sdk="iphonesimulator",
            arch="arm64",
            out_dir=self.tmp_dir / "runtime_no_device_debug",
            module_cache_dir=self.module_cache,
        )
        diag = res["diagnostics"]
        self.assertEqual(diag["failureLayer"], "runtime-no-device")
        self.assertEqual(diag["presentSymbols"], ["apploop_target_start_capture"])
        self.assertEqual(diag["missingSymbols"], [])
        self.assertEqual(diag["sourceFindings"], [])
        self.assertEqual(diag["probeSymbolsPresent"], [])
        self.assertEqual(diag["binaryPlatform"], "IOSSIMULATOR")

        rel = conditional_diag.build_v1(
            project_dir=FIXTURE_RUNTIME_NO_DEVICE,
            configuration="Release",
            sdk="iphonesimulator",
            arch="arm64",
            out_dir=self.tmp_dir / "runtime_no_device_release",
            module_cache_dir=self.module_cache,
        )
        self.assertEqual(rel["diagnostics"]["probeSymbolsPresent"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
