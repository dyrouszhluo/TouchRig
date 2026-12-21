import argparse
import json
from collections import defaultdict
from pathlib import Path


def read_evidence(path):
    observations = defaultdict(list)
    with path.open(encoding="utf-8") as evidence:
        for line in evidence:
            record = json.loads(line)
            observations[record["source"]].append(record["value"])
    return observations


def verify_replay(observations):
    for fixture, phases, segments in (
        ("pencil", ["hover", "down", "move", "up"], 2),
        ("finger", ["down", "move", "up"], 2),
        ("cancel", ["hover", "down", "move", "cancel"], 0),
    ):
        source = f"sdk.{fixture}"
        samples = observations[source]
        assert [sample["phase"] for sample in samples] == phases, source
        assert [sample["time"] for sample in samples] == sorted(sample["time"] for sample in samples), source
        assert all(0 <= sample[key] <= 1 for sample in samples for key in ("x", "y")), source
        assert all("touchType" not in sample and "maximumForce" not in sample for sample in samples), source
        assert observations[f"{source}.status"] == [
            {"delivered": "sdk", "subscribed": False, "count": len(phases)}
        ], source
        assert observations[f"{source}.strokeSegments"] == [segments], source

    pencil = observations["sdk.pencil"]
    assert pencil[0]["hoverDistance"] == 0.4
    assert all(len({sample[field] for sample in pencil[1:]}) == 3
               for field in ("force", "altitude", "azimuth"))
    assert all("force" not in sample for sample in observations["sdk.finger"])
    assert observations["document.status"] == [{"delivered": "document", "count": 3, "subscribed": False}]
    assert observations["document.pointCount"] == [3]
    assert observations["document.strokeCount"] == [1]
    assert observations["document.export"] == [True]
    assert observations["system.baseline.canvasStrokeCount"] == [0]


def group_pointers(samples):
    strokes = defaultdict(list)
    for sample in samples:
        strokes[sample["pointerId"]].append(sample)
    return list(strokes.values())


def is_complete(samples, final="up"):
    if len(samples) < (2 if final == "cancel" else 3):
        return False
    expected = ["down"] + ["move"] * (len(samples) - 2) + [final]
    return [sample["phase"] for sample in samples] == expected


def varied(samples, field, tolerance=0.001):
    values = [sample[field] for sample in samples if field in sample]
    return len(values) >= 2 and max(values) - min(values) > tolerance


def summarize_system(observations):
    # Sources are written only by the corresponding UIKit callbacks in the probe.
    pencil = [sample for sample in observations["system.pencil"] if sample.get("touchType") == 2]
    direct = [sample for sample in observations["system.direct"] if sample.get("touchType") == 0]
    completed = [stroke[:-1] for stroke in group_pointers(pencil) if is_complete(stroke)]
    stroke_signals = [
        {
            "pressure": varied(contact, "force") and all(
                sample.get("maximumForce", 0) > 0 for sample in contact
            ),
            "altitude": varied(contact, "altitude"),
            "azimuth": varied(contact, "azimuth"),
        }
        for contact in completed
    ]
    hover = observations["system.pencil.hoverRecognizer"]
    hover_active = [sample for sample in hover if sample["phase"] == "hover"]
    canvas_counts = observations["system.canvas.strokeCount"]
    system = {
        "pencilType": bool(pencil),
        "touchPhases": bool(completed),
        **{field: any(stroke[field] for stroke in stroke_signals)
           for field in ("pressure", "altitude", "azimuth")},
        "hover": any(0 < sample.get("hoverDistance", 0) <= 1 for sample in hover_active),
        "hoverEnd": any(sample["phase"] == "hoverEnd" for sample in hover),
        "cancel": any(is_complete(stroke, final="cancel") for stroke in group_pointers(pencil)),
        "canvasStroke": any(count > 0 for count in canvas_counts),
    }
    complete_pencil = any(all(stroke.values()) for stroke in stroke_signals)
    if complete_pencil and system["hover"] and system["hoverEnd"]:
        result = "verified"
    elif pencil or hover:
        result = "partial"
    else:
        result = "unobserved"
    return {
        "result": result,
        "signals": system,
        "sampleCounts": {"pencil": len(pencil), "pencilHover": len(hover), "direct": len(direct)},
        "fingerDrag": any(is_complete(stroke) for stroke in group_pointers(direct)),
        "pencilOnlyCanvasStrokeCount": canvas_counts[-1] if canvas_counts else 0,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--require-system", action="store_true")
    parser.add_argument("--require-finger", action="store_true")
    parser.add_argument("--require-empty-canvas", action="store_true")
    args = parser.parse_args()

    observations = read_evidence(args.evidence)
    verify_replay(observations)
    system = summarize_system(observations)
    print(json.dumps({"sdk": "verified", "document": "verified", "system": system},
                     indent=2, sort_keys=True))
    if args.require_system and system["result"] != "verified":
        return 3
    if args.require_finger and not system["fingerDrag"]:
        return 3
    if args.require_empty_canvas and system["signals"]["canvasStroke"]:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
