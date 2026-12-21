import unittest
from collections import defaultdict

from verify import summarize_system


def stroke(touch_type, *, pointer_id=0, end="up", max_force=1):
    return [
        {"touchType": touch_type, "pointerId": pointer_id,
         "phase": phase, "maximumForce": max_force, "force": force,
         "altitude": altitude, "azimuth": azimuth}
        for phase, force, altitude, azimuth in (
            ("down", 0.2, 0.5, 0.3),
            ("move", 0.8, 0.8, 0.7),
            (end, 0.3, 1.1, 1.2),
        )
    ]


class SystemEvidenceTest(unittest.TestCase):
    def setUp(self):
        self.observations = defaultdict(list)

    def test_sdk_and_finger_do_not_count_as_system_pencil(self):
        self.observations["sdk.pencil"] = stroke(2)
        self.observations["system.direct"] = stroke(0)
        system = summarize_system(self.observations)
        self.assertEqual(system["result"], "unobserved")
        self.assertTrue(system["fingerDrag"])

    def test_pencil_with_no_force_range_is_partial(self):
        self.observations["system.pencil"] = stroke(2, max_force=0)
        system = summarize_system(self.observations)
        self.assertEqual(system["result"], "partial")
        self.assertTrue(system["signals"]["touchPhases"])
        self.assertFalse(system["signals"]["pressure"])

    def test_native_touch_and_hover_pass_base_without_optional_signals(self):
        self.observations["system.pencil"] = stroke(2)
        self.observations["system.pencil.hoverRecognizer"] = [
            {"phase": "hover", "hoverDistance": 0.4},
            {"phase": "hoverEnd", "hoverDistance": 0},
        ]
        system = summarize_system(self.observations)
        self.assertEqual(system["result"], "verified")
        self.assertFalse(system["signals"]["canvasStroke"])
        self.assertFalse(system["signals"]["cancel"])

        self.observations["system.pencil"].extend(stroke(2, pointer_id=1, end="cancel"))
        self.observations["system.canvas.strokeCount"] = [1]
        system = summarize_system(self.observations)
        self.assertTrue(system["signals"]["cancel"])
        self.assertTrue(system["signals"]["canvasStroke"])


if __name__ == "__main__":
    unittest.main()
