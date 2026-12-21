from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from apploop import scenarios


def _valid_scenario(name: str = "custom-one", **overrides) -> dict:
    data = {
        "version": 1,
        "name": name,
        "app": {"path": "App.xcodeproj", "scheme": "ScanLogin"},
        "camera": "qr",
        "network": {"status": 200},
        "steps": [
            {"tap": "scanButton"},
            {"play": "camera"},
            {"expect": {"requests": 1}},
            {"expect": {"visible": "loggedIn"}},
        ],
    }
    data.update(overrides)
    return data


class TestScenarios(unittest.TestCase):
    def test_builtin_load_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            listed = scenarios.list_scenarios(proj)
            names = [item["name"] for item in listed]
            self.assertEqual(names, ["scan-blank", "scan-login", "scan-success"])
            self.assertNotIn("offline-check", names)

            s_login = scenarios.load(proj, "scan-login")
            self.assertEqual(s_login["network"]["status"], 500)
            self.assertEqual(s_login["camera"], "qr")

            s_success = scenarios.load(proj, "scan-success")
            self.assertEqual(s_success["network"]["status"], 200)

            s_blank = scenarios.load(proj, "scan-blank")
            self.assertEqual(s_blank["camera"], "blank")
            self.assertEqual(s_blank["steps"][2], {"expect": {"requests": 0}})
            self.assertIn({"expect": {"visible": "scanningIndicator"}}, s_blank["steps"])

    def test_project_override_and_custom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            sdir = proj / ".apploop" / "scenarios"
            sdir.mkdir(parents=True)
            (sdir / "scan-login.json").write_text(
                json.dumps(_valid_scenario("scan-login", network={"status": 401})),
                encoding="utf-8",
            )
            (sdir / "custom-one.json").write_text(
                json.dumps(_valid_scenario("custom-one")),
                encoding="utf-8",
            )
            loaded = scenarios.load(proj, "scan-login")
            self.assertEqual(loaded["network"]["status"], 401)

            listed = {item["name"]: item for item in scenarios.list_scenarios(proj)}
            self.assertEqual(listed["scan-login"]["source"], "project")
            self.assertEqual(listed["custom-one"]["source"], "project")
            self.assertEqual(listed["scan-success"]["source"], "builtin")

    def test_invalid_names_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            for bad in ("", "../scan-login", "a/b", "a\\b", "ScanLogin", "bad name", ".hidden", "offline-check"):
                with self.assertRaises(ValueError):
                    scenarios.load(proj, bad)

    def test_symlink_paths_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            proj = Path(tmp)
            out_file = Path(outside) / "evil.json"
            out_file.write_text(json.dumps(_valid_scenario("evil")), encoding="utf-8")

            sdir = proj / ".apploop" / "scenarios"
            sdir.mkdir(parents=True)
            (sdir / "evil.json").symlink_to(out_file)

            with self.assertRaises(ValueError):
                scenarios.load(proj, "evil")
            with self.assertRaises(ValueError):
                scenarios.list_scenarios(proj)

        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as outside:
            proj = Path(tmp)
            (proj / ".apploop").mkdir()
            (proj / ".apploop" / "scenarios").symlink_to(Path(outside))
            with self.assertRaises(ValueError):
                scenarios.load(proj, "scan-login")
            with self.assertRaises(ValueError):
                scenarios.list_scenarios(proj)

    def test_schema_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp)
            sdir = proj / ".apploop" / "scenarios"
            sdir.mkdir(parents=True)

            bad_cases = [
                _valid_scenario("bad", code="forbidden"),
                _valid_scenario("bad", version=2),
                _valid_scenario("wrong-name"),
                _valid_scenario("bad", app={"path": "../escape.xcodeproj", "scheme": "S"}),
                _valid_scenario("bad", app={"path": "/abs/App.xcodeproj", "scheme": "S"}),
                _valid_scenario("bad", camera="video"),
                _valid_scenario("bad", network={"status": 201}),
                _valid_scenario(
                    "bad",
                    camera="qr",
                    steps=[
                        {"tap": "scanButton"},
                        {"play": "camera"},
                        {"expect": {"requests": 0}},
                        {"expect": {"visible": "loggedIn"}},
                    ],
                ),
                _valid_scenario(
                    "bad",
                    camera="blank",
                    steps=[
                        {"tap": "scanButton"},
                        {"play": "camera"},
                        {"expect": {"requests": 1}},
                        {"expect": {"visible": "scanningIndicator"}},
                    ],
                ),
                _valid_scenario(
                    "bad",
                    steps=[
                        {"tap": "scanButton"},
                        {"play": "camera"},
                        {"expect": {"requests": 1}},
                    ],
                ),
            ]
            for idx, payload in enumerate(bad_cases):
                target = sdir / "bad.json"
                target.write_text(json.dumps(payload), encoding="utf-8")
                with self.subTest(case=idx):
                    with self.assertRaises(ValueError):
                        scenarios.load(proj, "bad")


if __name__ == "__main__":
    unittest.main()
