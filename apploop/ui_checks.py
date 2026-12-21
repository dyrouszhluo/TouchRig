"""Validated, text-free UI diagnostics shared by sessions and smoke runs."""

CHECK_REASONS = {
    "hittable": {
        "hittable": ("passed", "The target can receive a hit"),
        "target_not_found": ("failed", "No foreground target matched the identifier"),
        "target_not_visible": ("failed", "The target is hidden or outside the window"),
        "control_disabled": ("failed", "The control or an enclosing control is disabled"),
        "interaction_disabled": ("failed", "The view or an ancestor disables interaction"),
        "outside_hit_region": ("failed", "The center is outside the window or an ancestor's hit region"),
        "intercepted": ("failed", "The center hit is intercepted by another view or window"),
        "not_hittable": ("failed", "XCUITest could not compute a hit point"),
        "ambiguous_target": ("indeterminate", "More than one foreground target matched the identifier"),
        "overlapping_windows": ("indeterminate", "Overlapping windows have the same level"),
        "unsupported_target": ("indeterminate", "The UIKit check requires a UIControl"),
    },
    "notTruncated": {
        "text_fits": ("passed", "The full single line fits in the label"),
        "text_overflows": ("failed", "The single line needs more width than the label provides"),
        "target_not_found": ("failed", "No foreground UIKit view matched the identifier"),
        "target_not_visible": ("failed", "The label is hidden or outside the window"),
        "ambiguous_target": ("indeterminate", "More than one foreground target matched the identifier"),
        "unsupported_target": ("indeterminate", "The check requires a standard single-line UILabel with text"),
        "clipped_bounds": ("indeterminate", "The window or an ancestor clips the label bounds"),
        "font_adjustment": ("indeterminate", "The text needs font scaling or tightening to fit"),
        "unsupported_layout": ("indeterminate", "The label's layout could not be measured"),
    },
}
LAYOUT_CHECKS = frozenset(CHECK_REASONS)


def check_evidence(action, value):
    reason = value.get("reason") if isinstance(value, dict) else None
    reasons = CHECK_REASONS[action]
    if not isinstance(reason, str) or reason not in reasons:
        raise ValueError("The UI driver sent an invalid check result")
    status, _ = reasons[reason]
    evidence = {"status": status, "reason": reason}
    if reason in {"text_fits", "text_overflows", "font_adjustment"}:
        for key in ("availableWidth", "requiredWidth"):
            width = value.get(key)
            if type(width) not in (int, float) or not 0 < width <= 1_000_000:
                raise ValueError("The UI driver sent invalid text measurements")
            evidence[key] = width
        fits = evidence["requiredWidth"] <= evidence["availableWidth"]
        if fits != (reason == "text_fits"):
            raise ValueError("The UI driver sent inconsistent text measurements")
    return evidence
