import os
import re
import unittest

GATT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SWIFT_PATH = os.path.join(GATT_DIR, "AppLoopGATT.swift")
README_PATH = os.path.join(GATT_DIR, "README.md")


class GattProviderContractTests(unittest.TestCase):
    def setUp(self):
        with open(SWIFT_PATH, "r", encoding="utf-8") as f:
            self.swift = f.read()

    def test_foundation_only_no_corebluetooth(self):
        imports = re.findall(r"^\s*import\s+([A-Za-z0-9_]+)", self.swift, re.MULTILINE)
        self.assertTrue(imports, "Expected at least one import")
        self.assertEqual(set(imports), {"Foundation"})
        self.assertNotIn("CoreBluetooth", self.swift)
        self.assertNotIn("CBPeripheral", self.swift)
        self.assertNotIn("CBCentral", self.swift)

    def test_compile_guards_and_entrypoint(self):
        self.assertIn("DEBUG && targetEnvironment(simulator)", self.swift)
        self.assertIn("APPLOOP_GATT_HOST_TEST", self.swift)
        self.assertIn("public static func start()", self.swift)
        self.assertIn('environment["APPLOOP_GATT"] == "1"', self.swift)

    def test_all_contract_actions_and_characteristics_present(self):
        for action in (
            "inspect",
            "advertise",
            "scan",
            "connect",
            "read",
            "write",
            "subscribe",
            "notify",
            "disconnect",
            "reset",
        ):
            self.assertIn(f"case {action}", self.swift)
        self.assertIn('"2A37"', self.swift)
        self.assertIn('"FFF1"', self.swift)
        self.assertIn("ready.json", self.swift)
        self.assertIn("request.json", self.swift)
        self.assertIn("response.json", self.swift)

    def test_readme_documents_contract_and_limits(self):
        with open(README_PATH, "r", encoding="utf-8") as f:
            readme = f.read()
        self.assertIn("AppLoopGATT.start()", readme)
        self.assertIn("APPLOOP_GATT=1", readme)
        self.assertIn("Documents/AppLoopGATT/ready.json", readme)
        self.assertIn("Documents/AppLoopGATT/request.json", readme)
        self.assertIn("Documents/AppLoopGATT/response.json", readme)
        self.assertIn("2A37", readme)
        self.assertIn("FFF1", readme)
        self.assertIn("virtual", readme.lower())


if __name__ == "__main__":
    unittest.main()
