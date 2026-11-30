"""Conservative, production-safe picture and voice enhancement for exports.

The eight requested HSL saturation controls default to 100%, which is neutral:
emitting a filter for that state could only add risk, not colour quality. Non-neutral
values are now applied with the bundled FFmpeg ``huesaturation`` filter. That filter
has six native hue masks (r/y/g/c/b/m), so orange and purple are represented by
overlapping native masks; this is recorded in export evidence rather than claimed as
eight independent bands.

Clarity 100% maps to a luma-only unsharp amount of 0.18, the project's own
professional-finishing safety ceiling. This avoids the much harsher 1.00
unsharp setting while still giving a visible, detail-safe finish. Overall
saturation defaults to a slight 1.03, inside the existing cinematic grade limit
of 0.90-1.12, so it lifts colour without shifting hue or damaging skin tones.

Voice enhancement uses only filters already present in the bundled FFmpeg.  It
never changes playback rate, so A/V sync is preserved.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

# The eight requested colour families.  Aliases below accept the wording used
# in editing UIs without pretending FFmpeg has eight independent HSL ranges.
HSL_RANGES = (
    "red",
    "orange",
    "yellow",
    "green",
    "cyan",
    "blue",
    "purple",
    "magenta",
)
HSL_ALIASES = {
    "hsl_light_blue": "cyan",
    "hsl_violet": "purple",
    "hsl_pink": "magenta",
}
# Measured against the bundled FFmpeg with real decoded colour patches:
# r affects red/orange, y affects orange/yellow, b affects blue/purple,
# m affects purple/magenta.  Orange and purple therefore use overlapping masks.
HSL_NATIVE_MAP: dict[str, tuple[tuple[str, float], ...]] = {
    "red": (("r", 1.0),),
    "orange": (("r", 0.5), ("y", 0.5)),
    "yellow": (("y", 1.0),),
    "green": (("g", 1.0),),
    "cyan": (("c", 1.0),),
    "blue": (("b", 1.0),),
    "purple": (("b", 0.5), ("m", 0.5)),
    "magenta": (("m", 1.0),),
}
HSL_NATIVE_ORDER = ("r", "y", "g", "c", "b", "m")
DEFAULT_HSL = 100.0
MAX_HSL_POSITIVE_SHIFT = 0.45  # cap +200% to avoid clipping already-saturated footage
MIN_HSL_SHIFT = -1.0           # -1 is full desaturation for a 0% request
HSL_FILTER_STRENGTH = 25       # soft native range edges; measured stable on real frames
DEFAULT_CLARITY = 100.0        # percent, not the raw FFmpeg unsharp amount
DEFAULT_SATURATION = 1.03
MAX_UNSHARP = 0.18             # professional_finishing.MAX_SHARPEN_AMOUNT
VOICE_FILTER = (
    "aresample=48000,"
    "afftdn=nr=10:nf=-25,"
    "dynaudnorm=f=200:g=5,"
    "loudnorm=I=-16:TP=-1.5:LRA=11,"
    "aresample=48000,"
    "alimiter=limit=0.95"
)


def _number(value: Any, default: float, lo: float, hi: float, name: str) -> float:
    try:
        number = float(default if value in (None, "") else value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be a number.")
    if not math.isfinite(number) or not lo <= number <= hi:
        raise ValueError(f"{name} must be between {lo:g} and {hi:g}.")
    return number


def settings(body: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate the optional export request fields and return normalised values."""
    body = body or {}
    hsl = {}
    for name in HSL_RANGES:
        key = "hsl_" + name
        hsl[name] = _number(body.get(key, DEFAULT_HSL), DEFAULT_HSL, 0.0, 200.0, key + " saturation")
    for alias, target in HSL_ALIASES.items():
        if alias in body:
            hsl[target] = _number(body.get(alias), DEFAULT_HSL, 0.0, 200.0, alias + " saturation")
    return {
        "hsl": hsl,
        "clarity": _number(body.get("clarity"), DEFAULT_CLARITY, 0.0, 100.0, "Clarity"),
        "saturation": _number(body.get("global_saturation"), DEFAULT_SATURATION, 0.90, 1.12, "Overall saturation"),
        "audio_enhance": body.get("audio_enhance", True) is not False,
    }


def _hsl_filter(hsl: Mapping[str, float]) -> tuple[str, dict[str, float]]:
    """Map the eight requested percentages onto native huesaturation masks."""
    native = {name: 0.0 for name in HSL_NATIVE_ORDER}
    for name, percent in hsl.items():
        shift = (percent - DEFAULT_HSL) / 100.0
        shift = max(MIN_HSL_SHIFT, min(MAX_HSL_POSITIVE_SHIFT, shift))
        for mask, weight in HSL_NATIVE_MAP[name]:
            native[mask] += shift * weight
    applied = {}
    parts = []
    for mask in HSL_NATIVE_ORDER:
        shift = max(MIN_HSL_SHIFT, min(MAX_HSL_POSITIVE_SHIFT, native[mask]))
        if abs(shift) < 1e-9:
            continue
        applied[mask] = round(shift, 3)
        parts.append(
            f"huesaturation=saturation={shift:.3f}:colors={mask}:"
            f"lightness=1:strength={HSL_FILTER_STRENGTH}"
        )
    return ",".join(parts), applied


def video(body: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Return (filter chain, evidence). The chain is empty when nothing needs doing."""
    values = settings(body)
    hsl = values["hsl"]
    neutral_hsl = all(abs(value - DEFAULT_HSL) < 1e-9 for value in hsl.values())
    hsl_filter, native_shifts = _hsl_filter(hsl)
    parts = []
    if abs(values["saturation"] - 1.0) >= 1e-9:
        parts.append(f"eq=saturation={values['saturation']:.3f}")
    if hsl_filter:
        parts.append(hsl_filter)
    amount = MAX_UNSHARP * (values["clarity"] / 100.0)
    if amount >= 0.005:
        parts.append(f"unsharp=5:5:{amount:.3f}:5:5:0")
    evidence = {
        "hsl_percent": hsl,
        "hsl_neutral": neutral_hsl,
        "hsl_filter": hsl_filter or None,
        "hsl_native_shifts": native_shifts,
        "hsl_mapping": {name: [list(item) for item in masks] for name, masks in HSL_NATIVE_MAP.items()},
        "hsl_note": (
            "100% is neutral; no HSL filter is emitted"
            if neutral_hsl else
            "non-neutral values applied through bundled huesaturation; orange/purple use overlapping native masks"
        ),
        "hsl_positive_shift_cap": MAX_HSL_POSITIVE_SHIFT,
        "clarity_percent": values["clarity"],
        "clarity_unsharp_amount": round(amount, 3),
        "overall_saturation": values["saturation"],
        "skin_tone_protection": "lightness-preserving HSL with capped positive shift; luma-only unsharp; modest global saturation",
        "filter": ",".join(parts),
    }
    return ",".join(parts), evidence


def voice(body: Mapping[str, Any] | None, has_audio: bool) -> str | None:
    """Return the voice-chain filters, or None when there is no source voice."""
    if not has_audio or not settings(body)["audio_enhance"]:
        return None
    return VOICE_FILTER
