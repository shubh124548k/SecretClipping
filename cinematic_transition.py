"""Isolated cinematic transition engine for already-generated clips.

Phase 4 extends the Phase 1 post-clip architecture without modifying it. It reads
the existing edit plan and timeline, chooses a restrained transition only where a
real segment boundary supports one, and renders through a bounded FFmpeg boundary.
Phase 5 impact effects, speed ramps, impact flashes and camera shake remain out of
scope.
"""
from __future__ import annotations

import math
import re
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping

import cv2
import numpy as np

import cinematic_grade
import dynamic_motion
import encoders
import media_probe
import postclip_engine as engine
import storage

TRANSITION_VERSION = 1
TRANSITION_KEY = "postclip_transition"
PROFILES = frozenset({
    "auto", "dissolve", "crossfade", "fade", "zoom", "directional",
    "whip", "motion", "blur", "flash", "off",
})
KINDS = frozenset({
    "none", "dissolve", "crossfade", "fade_black", "zoom", "directional",
    "whip", "motion_aware", "blur", "flash",
})
DIRECTIONS = frozenset({"none", "left", "right", "up", "down"})
EASINGS = frozenset({"linear", "ease_in", "ease_out", "ease_in_out"})
MAX_SAMPLES = 10
ANALYSIS_SIDE = 320
MIN_WINDOW = 0.8
MAX_WINDOW = 2.0
MIN_TRANSITION_SECONDS = 0.18
MAX_TRANSITION_SECONDS = 0.75

_CORE_KIND = {
    "none": "cut",
    "dissolve": "dissolve",
    "crossfade": "dissolve",
    "fade_black": "fade",
    "zoom": "morph",
    "directional": "wipe",
    "whip": "wipe",
    "motion_aware": "wipe",
    "blur": "morph",
    "flash": "fade",
}
_XFADE_BASE = {
    "none": "none",
    "dissolve": "dissolve",
    "crossfade": "fade",
    "fade_black": "fadeblack",
    "zoom": "zoomin",
    "blur": "hblur",
    "flash": "fadewhite",
}
_DIRECTIONAL_XFADE = {
    "left": "wipeleft", "right": "wiperight", "up": "wipeup", "down": "wipedown",
}
_WHIP_XFADE = {
    "left": "smoothleft", "right": "smoothright", "up": "smoothup", "down": "smoothdown",
}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


class TransitionError(engine.PostClipError):
    """Base class for explicit Phase 4 failures."""


class AnalysisError(TransitionError):
    """Raised when representative boundary frames cannot be analysed safely."""


class DecisionError(TransitionError, ValueError):
    """Raised for invalid or unsafe transition decisions."""


class RenderError(TransitionError):
    """Raised when a transition render cannot be completed and validated."""


def _r(value: float) -> float:
    return round(float(value), 4)


def _num(value: float) -> str:
    return f"{float(value):.8f}"


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise DecisionError(f"{label} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise DecisionError(f"{label} must be a number") from exc
    if not math.isfinite(number):
        raise DecisionError(f"{label} must be finite")
    return number


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DecisionError(f"{label} must be an object")
    return dict(value)


def _keys(data: dict[str, Any], allowed: set[str], label: str, required: tuple[str, ...] = ()) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise DecisionError(f"{label} has unsupported fields: {', '.join(extra)}")
    missing = [key for key in required if key not in data]
    if missing:
        raise DecisionError(f"{label} is missing: {', '.join(missing)}")


def _text(value: Any, label: str, maximum: int = 200) -> str:
    if not isinstance(value, str):
        raise DecisionError(f"{label} must be text")
    value = value.strip()
    if len(value) > maximum:
        raise DecisionError(f"{label} is too long")
    return value


def _bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise DecisionError(f"{label} must be true or false")
    return value


@dataclass(frozen=True)
class TransitionStats:
    """JSON-safe evidence summary for one edit boundary; never stores frames."""

    source: str
    width: int
    height: int
    duration: float
    fps: float
    boundary: float
    left_start: float
    left_end: float
    right_start: float
    right_end: float
    window: float
    samples: int
    luma_before: float
    luma_after: float
    edge_before: float
    edge_after: float
    diff_mean: float
    diff_p95: float
    temporal_diff: float
    drift_x: float
    drift_y: float
    stability: float
    direction_x: float
    direction_y: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "TransitionStats":
        data = _mapping(value, "transition_stats")
        names = tuple(cls.__dataclass_fields__)
        _keys(data, set(names), "transition_stats", names)
        values: dict[str, Any] = {}
        for name in names:
            raw = data[name]
            if name == "source":
                values[name] = _text(raw, "transition_stats.source", 1000)
            elif name in ("width", "height", "samples"):
                values[name] = int(_finite(raw, f"transition_stats.{name}"))
            else:
                values[name] = _finite(raw, f"transition_stats.{name}")
        return cls(**values)


def _xfade_name(kind: str, direction: str) -> str:
    if kind in ("directional", "whip", "motion_aware"):
        if direction == "left":
            return _WHIP_XFADE["left"] if kind in ("whip", "motion_aware") else _DIRECTIONAL_XFADE["left"]
        if direction == "right":
            return _WHIP_XFADE["right"] if kind in ("whip", "motion_aware") else _DIRECTIONAL_XFADE["right"]
        if direction == "up":
            return _WHIP_XFADE["up"] if kind in ("whip", "motion_aware") else _DIRECTIONAL_XFADE["up"]
        if direction == "down":
            return _WHIP_XFADE["down"] if kind in ("whip", "motion_aware") else _DIRECTIONAL_XFADE["down"]
        raise DecisionError(f"transition kind {kind} needs a direction")
    if kind not in _XFADE_BASE:
        raise DecisionError(f"unsupported transition kind: {kind}")
    return _XFADE_BASE[kind]


def _sample_gray(capture: cv2.VideoCapture, stamp: float, size: tuple[int, int]) -> np.ndarray | None:
    capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
    ok, frame = capture.read()
    if not ok or frame is None or not getattr(frame, "size", 0):
        return None
    small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)


def analyze_boundary(
    path: Any,
    left_end: float,
    right_start: float,
    window: float = 1.0,
    samples: int = 6,
    timeout: float = 20.0,
) -> TransitionStats:
    """Probe and sample both sides of one timeline boundary without loading the full clip."""
    try:
        source = storage.validate_within_project(Path(path), "transition source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"transition source is missing: {source}")
    try:
        info = media_probe.probe_media(source, timeout=timeout)
        count = int(samples)
        left_end = float(left_end)
        right_start = float(right_start)
        window = float(window)
    except (TypeError, ValueError, OverflowError, media_probe.MediaProbeError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not info.has_video or info.video_width <= 0 or info.video_height <= 0 or info.duration <= 0:
        raise AnalysisError("transition source has no usable video stream or duration")
    if window < 0.1 or window > info.duration / 2.0:
        raise AnalysisError("transition analysis window is outside the source duration")
    if left_end < window - 1e-6 or right_start + window > info.duration + 1e-6:
        raise AnalysisError("transition boundary does not have enough footage on both sides")
    count = max(3, min(MAX_SAMPLES, count))

    scale = min(1.0, ANALYSIS_SIDE / float(max(info.video_width, info.video_height)))
    size = (max(2, int(info.video_width * scale)), max(2, int(info.video_height * scale)))
    margin = 1.0 / max(info.video_frame_rate or 30.0, 1.0)
    before_stamps = [left_end - window + window * index / (count - 1) for index in range(count - 1)]
    before_stamps.append(max(0.0, left_end - margin))
    after_stamps = [right_start + margin + (window - margin) * index / (count - 1) for index in range(count)]

    capture = cv2.VideoCapture(str(source))
    if not capture.isOpened():
        raise AnalysisError("OpenCV could not open the transition source")
    before: list[np.ndarray] = []
    after: list[np.ndarray] = []
    try:
        for stamp in before_stamps:
            gray = _sample_gray(capture, stamp, size)
            if gray is not None:
                before.append(gray)
        for stamp in after_stamps:
            gray = _sample_gray(capture, stamp, size)
            if gray is not None:
                after.append(gray)
    finally:
        capture.release()
    if len(before) < 3 or len(after) < 3:
        raise AnalysisError("could not sample both sides of the transition boundary")

    before_values = [gray.astype(np.float32) for gray in before]
    after_values = [gray.astype(np.float32) for gray in after]
    luma_before = float(np.mean([np.mean(item) for item in before_values]))
    luma_after = float(np.mean([np.mean(item) for item in after_values]))
    edge_before = float(np.mean([np.mean(cv2.Canny(gray, 50, 140) > 0) for gray in before]))
    edge_after = float(np.mean([np.mean(cv2.Canny(gray, 50, 140) > 0) for gray in after]))

    temporal = [float(np.mean(cv2.absdiff(a, b))) for a, b in zip(before_values, before_values[1:])]
    temporal += [float(np.mean(cv2.absdiff(a, b))) for a, b in zip(after_values, after_values[1:])]
    boundary_delta = cv2.absdiff(before_values[-1], after_values[0])
    diff_mean = float(np.mean(boundary_delta))
    diff_p95 = float(np.percentile(boundary_delta, 95))
    temporal_diff = float(np.mean(temporal)) if temporal else 0.0

    height, width = before[0].shape
    window_kernel = cv2.createHanningWindow((width, height), cv2.CV_32F)
    drift_x = 0.0
    drift_y = 0.0
    try:
        shift, response = cv2.phaseCorrelate(before_values[-1], after_values[0], window_kernel)
        if response > 0.10:
            drift_x = float(shift[0]) / float(width)
            drift_y = float(shift[1]) / float(height)
    except cv2.error:
        pass
    stability = _clamp(1.0 - temporal_diff / 70.0 - (abs(drift_x) + abs(drift_y)) * 8.0, 0.0, 1.0)

    return TransitionStats(
        source=str(source.resolve()), width=int(info.video_width), height=int(info.video_height),
        duration=_r(info.duration), fps=_r(info.video_frame_rate), boundary=_r(left_end),
        left_start=_r(left_end - window), left_end=_r(left_end), right_start=_r(right_start),
        right_end=_r(right_start + window), window=_r(window), samples=len(before) + len(after),
        luma_before=_r(luma_before), luma_after=_r(luma_after),
        edge_before=_r(edge_before), edge_after=_r(edge_after),
        diff_mean=_r(diff_mean), diff_p95=_r(diff_p95), temporal_diff=_r(temporal_diff),
        drift_x=_r(drift_x), drift_y=_r(drift_y), stability=_r(stability),
        direction_x=_r(drift_x), direction_y=_r(drift_y),
    )


@dataclass(frozen=True)
class TransitionDecision:
    """Validated, inspectable transition values for one edit boundary."""

    id: str
    profile: str
    kind: str
    direction: str
    easing: str
    enabled: bool
    rejected: bool
    duration: float
    fps: float
    width: int
    height: int
    source_duration: float
    timeline_duration: float
    boundary: float
    source_boundary: float
    start: float
    end: float
    window: float
    intensity: float
    xfade: str
    reasons: tuple[str, ...] = ()
    analysis: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        data["transition_version"] = TRANSITION_VERSION
        return data

    def core_transition(self) -> engine.TransitionDecision:
        """Project the extended decision into the existing Phase 1 transition fields."""
        return engine.TransitionDecision(
            id=self.id,
            start=self.start,
            duration=self.duration if self.enabled else 0.0,
            kind=_CORE_KIND[self.kind],
            easing=self.easing,
            enabled=self.enabled,
        )

    @classmethod
    def from_mapping(cls, value: Any) -> "TransitionDecision":
        data = _mapping(value, "transition_decision")
        names = set(cls.__dataclass_fields__)
        _keys(data, names | {"transition_version"}, "transition_decision", tuple(cls.__dataclass_fields__))
        version = int(_finite(data.get("transition_version", TRANSITION_VERSION), "transition_decision.transition_version"))
        if version != TRANSITION_VERSION:
            raise DecisionError(f"unsupported transition decision version: {version}")
        reasons = data["reasons"]
        if not isinstance(reasons, (list, tuple)):
            raise DecisionError("transition_decision.reasons must be a list")
        analysis = data["analysis"]
        if not isinstance(analysis, Mapping):
            raise DecisionError("transition_decision.analysis must be an object")
        values: dict[str, Any] = {}
        for name in cls.__dataclass_fields__:
            raw = data[name]
            if name in ("id", "profile", "kind", "direction", "easing", "xfade"):
                values[name] = _text(raw, f"transition_decision.{name}", 80)
            elif name in ("enabled", "rejected"):
                values[name] = _bool(raw, f"transition_decision.{name}")
            elif name == "reasons":
                values[name] = tuple(_text(item, "transition_decision.reason", 300) for item in reasons)
            elif name == "analysis":
                values[name] = dict(analysis)
            elif name in ("width", "height"):
                values[name] = int(_finite(raw, f"transition_decision.{name}"))
            else:
                values[name] = _finite(raw, f"transition_decision.{name}")
        decision = cls(**values)
        issues = validate_transition_decision(decision)
        if issues:
            raise DecisionError("invalid transition decision: " + "; ".join(issues))
        return decision


def validate_transition_decision(decision: TransitionDecision) -> tuple[str, ...]:
    """Return all safety issues; an empty tuple means the decision is renderable."""
    issues: list[str] = []
    if not _NAME.fullmatch(decision.id):
        issues.append("invalid transition id")
    if decision.profile not in PROFILES:
        issues.append("unsupported transition profile")
    if decision.kind not in KINDS:
        issues.append("unsupported transition kind")
    if decision.direction not in DIRECTIONS:
        issues.append("unsupported transition direction")
    if decision.easing not in EASINGS:
        issues.append("unsupported easing")
    if decision.width <= 0 or decision.height <= 0:
        issues.append("dimensions must be positive numbers")
    elif decision.enabled and (decision.width % 2 or decision.height % 2):
        issues.append("transition dimensions must be even numbers")
    if decision.fps <= 0 or decision.source_duration <= 0 or decision.timeline_duration <= 0:
        issues.append("fps, source duration and timeline duration must be positive")
    if decision.window < 0.2 or decision.window > MAX_WINDOW:
        issues.append("transition window is outside its safe range")
    if not 0.0 <= decision.intensity <= 1.0:
        issues.append("intensity is outside its safe range")
    if decision.rejected and decision.enabled:
        issues.append("a rejected decision cannot remain enabled")
    if decision.kind == "none":
        if decision.enabled:
            issues.append("no-transition decisions cannot be enabled")
        if decision.duration != 0.0:
            issues.append("no-transition decisions must have zero duration")
    elif not decision.enabled:
        issues.append("a non-none decision must be enabled")
    elif decision.duration < MIN_TRANSITION_SECONDS or decision.duration > MAX_TRANSITION_SECONDS:
        issues.append("transition duration is outside its safe range")
    elif decision.duration > decision.window * 0.8 + 1e-6:
        issues.append("transition duration exceeds the analysis window")
    if decision.source_boundary < 0 or decision.source_boundary > decision.source_duration + 1e-6:
        issues.append("transition source boundary is outside the source duration")
    if decision.boundary < 0 or decision.boundary > decision.timeline_duration + 1e-6:
        issues.append("transition timeline boundary is outside the timeline")
    if decision.start < 0 or decision.end > decision.timeline_duration + 1e-6 or decision.end < decision.start:
        issues.append("transition time range is invalid")
    if decision.enabled and abs(decision.start - (decision.boundary - decision.duration / 2.0)) > 1e-4:
        issues.append("transition start does not match the boundary")
    if decision.enabled and abs(decision.end - (decision.boundary + decision.duration / 2.0)) > 1e-4:
        issues.append("transition end does not match the boundary")
    analysis_boundary = decision.analysis.get("boundary")
    if analysis_boundary is not None:
        try:
            if abs(float(analysis_boundary) - decision.source_boundary) > 1e-3:
                issues.append("analysis boundary does not match the source boundary")
        except (TypeError, ValueError, OverflowError):
            issues.append("analysis boundary is not a number")
    try:
        expected = _xfade_name(decision.kind, decision.direction)
        if decision.xfade != expected:
            issues.append("transition filter does not match kind and direction")
    except DecisionError as exc:
        issues.append(str(exc))
    if decision.kind in ("impact", "shake", "action", "motion_blur", "speed_ramp"):
        issues.append("phase 5 effects are not allowed in phase 4")
    return tuple(issues)


def _no_transition(
    profile: str,
    stats: TransitionStats | None,
    reasons: tuple[str, ...],
    rejected: bool,
    *,
    boundary: float | None = None,
    source_boundary: float | None = None,
    timeline_duration: float | None = None,
    window: float | None = None,
    width: int = 1080,
    height: int = 1920,
    fps: float = 30.0,
    source_duration: float = 0.0,
    analysis: dict[str, Any] | None = None,
) -> TransitionDecision:
    source_boundary_value = stats.boundary if stats is not None else float(
        source_boundary if source_boundary is not None else (boundary or 0.0)
    )
    boundary_value = stats.boundary if stats is not None else float(boundary or source_boundary_value)
    window_value = stats.window if stats is not None else float(window or MIN_WINDOW)
    duration_value = stats.duration if stats is not None else float(source_duration)
    timeline_value = stats.duration if stats is not None else float(
        timeline_duration if timeline_duration is not None else source_duration
    )
    width_value = stats.width if stats is not None else int(width)
    height_value = stats.height if stats is not None else int(height)
    fps_value = stats.fps if stats is not None else float(fps)
    summary = dict(stats.to_dict()) if stats is not None else dict(analysis or {})
    if summary.get("boundary") is None:
        summary["boundary"] = _r(source_boundary_value)
    return TransitionDecision(
        id="transition-1", profile=profile, kind="none", direction="none", easing="linear",
        enabled=False, rejected=rejected, duration=0.0, fps=fps_value, width=width_value,
        height=height_value, source_duration=max(duration_value, source_boundary_value),
        timeline_duration=max(timeline_value, boundary_value),
        boundary=_r(boundary_value), source_boundary=_r(source_boundary_value),
        start=_r(boundary_value), end=_r(boundary_value),
        window=_r(window_value), intensity=0.0, xfade="none", reasons=reasons, analysis=summary,
    )


def _direction(stats: TransitionStats) -> str:
    if abs(stats.direction_x) >= abs(stats.direction_y):
        return "right" if stats.direction_x >= 0 else "left"
    return "down" if stats.direction_y >= 0 else "up"


def decide_transition(
    stats: TransitionStats | Mapping[str, Any],
    profile: str = "auto",
    *,
    timeline_boundary: float | None = None,
    source_boundary: float | None = None,
    timeline_duration: float | None = None,
) -> TransitionDecision:
    """Choose a restrained transition from boundary evidence, or explicitly choose none."""
    if not isinstance(stats, TransitionStats):
        stats = TransitionStats.from_mapping(stats)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported transition profile: {profile}")
    source_boundary_value = float(stats.boundary if source_boundary is None else source_boundary)
    boundary_value = float(source_boundary_value if timeline_boundary is None else timeline_boundary)
    timeline_value = float(stats.duration if timeline_duration is None else timeline_duration)
    no_transition = lambda issues, rejected: _no_transition(
        profile, stats, issues, rejected,
        boundary=boundary_value, source_boundary=source_boundary_value,
        timeline_duration=timeline_value,
    )
    if profile == "off":
        return no_transition(("transition disabled by profile",), False)

    reasons: list[str] = []
    if stats.samples < 6 or stats.window < MIN_WINDOW:
        return no_transition(("not enough footage around the boundary",), True)
    if stats.temporal_diff > 32.0 or stats.stability < 0.42:
        return no_transition(("unstable footage near the boundary",), True)
    if stats.diff_mean < 6.0 and stats.temporal_diff < 6.0 and stats.stability > 0.72:
        return no_transition(("continuous footage: transition unnecessary",), False)

    vertical = stats.height > stats.width
    intensity = _clamp(0.42 - stats.temporal_diff / 130.0 + stats.diff_mean / 220.0, 0.18, 0.78)
    if vertical:
        intensity *= 0.88
    intensity = _r(intensity)
    reasons.append("busy boundary: restrained transition" if stats.diff_mean > 22.0 else "clear boundary: smooth transition")

    direction = _direction(stats)
    luma_shift = abs(stats.luma_after - stats.luma_before)
    if profile == "auto":
        if luma_shift > 45.0:
            kind = "fade_black"
            reasons.append("strong brightness change: fade through black")
        elif abs(stats.direction_x) > 0.008 or abs(stats.direction_y) > 0.008:
            kind = "motion_aware"
            reasons.append("directional continuity: motion-aware transition")
        elif stats.diff_mean > 26.0:
            kind = "dissolve"
            reasons.append("distinct segments: gentle dissolve")
        else:
            kind = "crossfade"
            reasons.append("moderate boundary: crossfade")
    else:
        kind = {
            "dissolve": "dissolve", "crossfade": "crossfade", "fade": "fade_black",
            "zoom": "zoom", "directional": "directional", "whip": "whip",
            "motion": "motion_aware", "blur": "blur", "flash": "flash",
        }[profile]
        reasons.append(f"explicit {profile} profile")

    if kind == "fade_black" and luma_shift < 20.0 and profile == "auto":
        return no_transition(("fade-through-black is not justified",), True)
    if kind == "flash":
        if stats.diff_mean < 30.0 or stats.temporal_diff > 12.0:
            return no_transition(("subtle flash is not justified by a clean hard cut",), True)
        reasons.append("restrained white flash only; no impact effect")

    base_duration = {
        "dissolve": 0.42, "crossfade": 0.40, "fade_black": 0.50, "zoom": 0.36,
        "directional": 0.38, "whip": 0.22, "motion_aware": 0.34, "blur": 0.32,
        "flash": 0.20,
    }[kind]
    duration = _r(_clamp(
        base_duration * (0.75 + 0.5 * intensity),
        MIN_TRANSITION_SECONDS,
        min(MAX_TRANSITION_SECONDS, stats.window * 0.7),
    ))
    decision = TransitionDecision(
        id="transition-1", profile=profile, kind=kind, direction=direction,
        easing="ease_in_out", enabled=True, rejected=False, duration=duration,
        fps=stats.fps, width=stats.width, height=stats.height,
        source_duration=stats.duration, timeline_duration=timeline_value,
        boundary=_r(boundary_value), source_boundary=_r(source_boundary_value),
        start=_r(boundary_value - duration / 2.0), end=_r(boundary_value + duration / 2.0),
        window=stats.window, intensity=intensity, xfade=_xfade_name(kind, direction),
        reasons=tuple(reasons), analysis=stats.to_dict(),
    )
    issues = validate_transition_decision(decision)
    if issues:
        return no_transition(("adaptive values exceeded safety limits",), True)
    return decision


def _boundary_context(
    plan: engine.EditPlan, boundary: float
) -> tuple[engine.TimelineSegment, engine.TimelineSegment] | None:
    enabled = tuple(segment for segment in plan.timeline if segment.enabled)
    for left, right in zip(enabled, enabled[1:]):
        if abs(left.end - right.start) <= 1e-6 and abs(left.end - boundary) <= 1e-4:
            return left, right
    return None


def _source_window_supported(
    context: tuple[engine.TimelineSegment, engine.TimelineSegment],
    decision: TransitionDecision,
) -> bool:
    left, right = context
    return (
        left.source_end - left.source_start >= decision.window - 1e-6
        and right.source_end - right.source_start >= decision.window - 1e-6
        and left.source_end - decision.duration >= left.source_start - 1e-6
        and right.source_start + decision.duration <= right.source_end + 1e-6
    )


def apply_to_plan(plan: engine.EditPlan, decision: TransitionDecision) -> engine.EditPlan:
    """Attach a validated decision to a copy of the Phase 1 plan."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    issues = validate_transition_decision(decision)
    if issues:
        raise DecisionError("invalid transition decision: " + "; ".join(issues))
    context = _boundary_context(plan, decision.boundary) if decision.enabled else None
    if decision.enabled and (context is None or not _source_window_supported(context, decision)):
        raise DecisionError("enabled transitions require a real, wide-enough timeline boundary")
    core = decision.core_transition()
    transitions = [item for item in plan.decisions.transitions if item.id != core.id]
    transitions.append(core)
    transitions.sort(key=lambda item: (item.start, item.id))
    metadata = dict(plan.metadata)
    metadata[TRANSITION_KEY] = decision.to_dict()
    updated = replace(
        plan,
        decisions=replace(plan.decisions, transitions=tuple(transitions)),
        metadata=metadata,
    )
    engine.require_valid_plan(updated)
    return updated


def decision_from_plan(plan: engine.EditPlan) -> TransitionDecision | None:
    """Read and cross-check transition metadata against the Phase 1 transition fields."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    raw = plan.metadata.get(TRANSITION_KEY)
    if raw is None:
        return None
    decision = TransitionDecision.from_mapping(raw)
    matches = [item for item in plan.decisions.transitions if item.id == decision.id]
    if len(matches) != 1 or matches[0] != decision.core_transition():
        raise DecisionError("transition metadata does not match plan transition fields")
    return decision


def decide_for_plan(
    plan: engine.EditPlan, profile: str = "auto", window: float = 1.0
) -> TransitionDecision:
    """Find the best supported timeline boundary and decide whether to transition there."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported transition profile: {profile}")
    try:
        source = storage.validate_within_project(Path(plan.source.path), "transition source")
        window = float(window)
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise DecisionError(str(exc)) from exc
    if not source.is_file():
        raise DecisionError(f"transition source is missing: {source}")

    enabled = tuple(segment for segment in plan.timeline if segment.enabled)
    timeline_duration = float(sum(segment.end - segment.start for segment in enabled))
    candidates = [
        (left, right) for left, right in zip(enabled, enabled[1:])
        if abs(left.end - right.start) <= 1e-6
    ]
    safe_window = _clamp(min(window, plan.source.duration / 2.0, timeline_duration / 2.0), 0.2, MAX_WINDOW)
    if profile == "off" or not candidates:
        boundary = min(
            candidates[0][0].end if candidates else timeline_duration / 2.0,
            timeline_duration,
        )
        source_boundary = min(
            candidates[0][0].source_end if candidates else plan.source.duration / 2.0,
            plan.source.duration,
        )
        return _no_transition(
            profile, None,
            ("transition disabled by profile",) if profile == "off" else ("no supported timeline boundary",),
            False, boundary=boundary, source_boundary=source_boundary,
            timeline_duration=timeline_duration, window=safe_window,
            width=plan.render.width, height=plan.render.height, fps=plan.render.fps,
            source_duration=plan.source.duration,
        )

    usable = [
        (left, right) for left, right in candidates
        if left.source_end - left.source_start >= safe_window + MAX_TRANSITION_SECONDS
        and right.source_end - right.source_start >= safe_window + MAX_TRANSITION_SECONDS
        and left.source_end >= safe_window
        and right.source_start + safe_window <= plan.source.duration + 1e-6
    ]
    if not usable:
        return _no_transition(
            profile, None, ("segments are too short for a safe transition",), True,
            boundary=candidates[0][0].end, source_boundary=candidates[0][0].source_end,
            timeline_duration=timeline_duration, window=safe_window,
            width=plan.render.width, height=plan.render.height,
            fps=plan.render.fps, source_duration=plan.source.duration,
        )

    best: tuple[TransitionStats, TransitionDecision] | None = None
    for left, right in usable:
        try:
            stats = analyze_boundary(source, left.source_end, right.source_start, window=safe_window)
        except AnalysisError as exc:
            raise DecisionError(str(exc)) from exc
        adapted = replace(
            stats, width=plan.render.width, height=plan.render.height,
            fps=plan.render.fps, duration=plan.source.duration,
        )
        decision = decide_transition(
            adapted, profile,
            timeline_boundary=left.end, source_boundary=left.source_end,
            timeline_duration=timeline_duration,
        )
        if best is None or stats.diff_mean > best[0].diff_mean:
            best = (stats, decision)
    assert best is not None
    return best[1]


def transition_filter(decision: TransitionDecision) -> str:
    """Return the bounded xfade primitive, or an empty chain for no transition."""
    issues = validate_transition_decision(decision)
    if issues:
        raise DecisionError("invalid transition decision: " + "; ".join(issues))
    if not decision.enabled or decision.kind == "none":
        return ""
    return (
        f"xfade=transition={decision.xfade}:duration={_num(decision.duration)}:offset=0"
    )


def _probe_checks(expected_duration: float, source: media_probe.MediaInfo,
                  output: media_probe.MediaInfo) -> list[str]:
    issues: list[str] = []
    if not output.has_video:
        issues.append("output has no video stream")
        return issues
    if output.video_width != source.video_width or output.video_height != source.video_height:
        issues.append("output resolution changed")
    source_ratio = source.video_width / float(source.video_height)
    output_ratio = output.video_width / float(output.video_height)
    if abs(source_ratio - output_ratio) > 0.01:
        issues.append("aspect ratio changed")
    if source.video_frame_rate > 0 and abs(output.video_frame_rate - source.video_frame_rate) > 0.25:
        issues.append("output frame rate changed")
    tolerance = max(0.12, expected_duration * 0.05)
    if abs(output.duration - expected_duration) > tolerance:
        issues.append("output duration changed")
    if output.has_audio != source.has_audio:
        issues.append("audio presence changed")
    return issues


def _frame_metrics(video: Path, samples: int = 8, timeout: float = 20.0) -> dict[str, float]:
    info = media_probe.probe_media(video, timeout=timeout)
    capture = cv2.VideoCapture(str(video))
    if not capture.isOpened():
        return {"black_frame_fraction": 1.0, "border_black": 1.0, "luma_min": 0.0,
                "luma_max": 0.0, "max_frame_delta": 0.0}
    luma: list[float] = []
    border: list[float] = []
    frames: list[np.ndarray] = []
    try:
        count = max(3, min(samples, MAX_SAMPLES))
        for index in range(count):
            stamp = info.duration * index / max(count - 1, 1)
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            frames.append(gray)
            luma.append(float(np.mean(gray)))
            height, width = gray.shape
            band = max(1, min(height, width) // 50)
            border_value = np.concatenate((
                gray[:band, :].ravel(), gray[-band:, :].ravel(),
                gray[:, :band].ravel(), gray[:, -band:].ravel(),
            ))
            border.append(float(np.mean(border_value <= 3)))
    finally:
        capture.release()
    deltas = [
        float(np.mean(cv2.absdiff(a, b))) for a, b in zip(frames, frames[1:])
    ]
    return {
        "black_frame_fraction": _r(float(np.mean([value < 8.0 for value in luma]))) if luma else 1.0,
        "border_black": _r(float(np.mean(border))) if border else 1.0,
        "luma_min": _r(min(luma)) if luma else 0.0,
        "luma_max": _r(max(luma)) if luma else 0.0,
        "max_frame_delta": _r(max(deltas)) if deltas else 0.0,
    }


def _filter_graph(
    decision: TransitionDecision,
    context: tuple[engine.TimelineSegment, engine.TimelineSegment] | None,
    has_audio: bool,
) -> tuple[str, float, str]:
    """Build the bounded trim/xfade/concat graph and its expected output duration."""
    window = decision.window
    duration = decision.duration
    parts: list[str] = []
    if decision.enabled and context is not None:
        left, right = context
        pre_len = window - duration / 2.0
        pre_start = left.source_end - pre_len
        left_start = left.source_end - duration
        right_start = right.source_start
        right_end = right.source_start + duration
        post_start = right_end
        post_end = post_start + pre_len
        parts.extend((
            "[0:v]split=4[va][vb][vc][vd]",
            f"[va]trim=start={_num(pre_start)}:end={_num(left.source_end)},setpts=PTS-STARTPTS[vpre]",
            f"[vb]trim=start={_num(left_start)}:end={_num(left.source_end)},setpts=PTS-STARTPTS[vleft]",
            f"[vc]trim=start={_num(right_start)}:end={_num(right_end)},setpts=PTS-STARTPTS[vright]",
            f"[vd]trim=start={_num(post_start)}:end={_num(post_end)},setpts=PTS-STARTPTS[vpost]",
            f"[vleft][vright]xfade=transition={decision.xfade}:duration={_num(duration)}:offset=0[vmid]",
            "[vpre][vmid][vpost]concat=n=3:v=1:a=0[basev]",
        ))
        if has_audio:
            parts.extend((
                "[0:a]asplit=4[aa][ab][ac][ad]",
                f"[aa]atrim=start={_num(pre_start)}:end={_num(left.source_end)},asetpts=PTS-STARTPTS[apre]",
                f"[ab]atrim=start={_num(left_start)}:end={_num(left.source_end)},asetpts=PTS-STARTPTS[aleft]",
                f"[ac]atrim=start={_num(right_start)}:end={_num(right_end)},asetpts=PTS-STARTPTS[aright]",
                f"[ad]atrim=start={_num(post_start)}:end={_num(post_end)},asetpts=PTS-STARTPTS[apost]",
                f"[aleft][aright]acrossfade=d={_num(duration)}:c1=tri:c2=tri[amid]",
                "[apre][amid][apost]concat=n=3:v=0:a=1[outa]",
            ))
        expected = 2.0 * window
        return ";".join(parts), expected, "[basev]"

    if context is not None:
        left, right = context
        boundary = left.source_end
    else:
        boundary = decision.source_boundary
    boundary = _clamp(boundary, 0.0, decision.source_duration)
    windows = (
        (max(0.0, boundary - window), boundary),
        (boundary, min(decision.source_duration, boundary + window)),
    )
    windows = tuple((start, end) for start, end in windows if end - start > 1e-3)
    if not windows:
        raise DecisionError("transition window has no readable frames")
    count = len(windows)
    video_inputs = "".join(f"[vsrc{index}]" for index in range(count))
    video_labels = "".join(f"[vseg{index}]" for index in range(count))
    parts.append(f"[0:v]split={count}{video_inputs}")
    for index, (start, end) in enumerate(windows):
        parts.append(
            f"[vsrc{index}]trim=start={_num(start)}:end={_num(end)},"
            f"setpts=PTS-STARTPTS[vseg{index}]"
        )
    parts.append(f"{video_labels}concat=n={count}:v=1:a=0[basev]")
    if has_audio:
        audio_inputs = "".join(f"[asrc{index}]" for index in range(count))
        audio_labels = "".join(f"[aseg{index}]" for index in range(count))
        parts.append(f"[0:a]asplit={count}{audio_inputs}")
        for index, (start, end) in enumerate(windows):
            parts.append(
                f"[asrc{index}]atrim=start={_num(start)}:end={_num(end)},"
                f"asetpts=PTS-STARTPTS[aseg{index}]"
            )
        parts.append(f"{audio_labels}concat=n={count}:v=0:a=1[outa]")
    expected = float(sum(end - start for start, end in windows))
    return ";".join(parts), expected, "[basev]"


def render_transition(
    plan: engine.EditPlan,
    decision: TransitionDecision | None = None,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
    include_grading: bool = True,
    include_motion: bool = True,
) -> dict[str, Any]:
    """Render an explicit validated transition to a separate output, then validate it."""
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise RenderError("no transition decision is attached to the plan")
    issues = validate_transition_decision(resolved)
    if issues:
        raise RenderError("invalid transition decision: " + "; ".join(issues))
    engine.require_valid_plan(plan, verify_source=True)
    intent = engine.prepare_render(plan, name=output_name, data_root=data_root, allow_overwrite=allow_overwrite)
    source_path = Path(intent.source_path)
    final_path = Path(intent.output_path)
    source_info = media_probe.probe_media(source_path, timeout=timeout)
    if not source_info.has_video or source_info.video_width <= 0 or source_info.video_height <= 0:
        raise RenderError("source video stream is unusable")
    if (source_info.video_width, source_info.video_height) != (plan.render.width, plan.render.height):
        raise RenderError("transition render requires plan dimensions to match the source")
    if (source_info.video_width, source_info.video_height) != (resolved.width, resolved.height):
        raise RenderError("transition decision dimensions do not match the source")

    context = _boundary_context(plan, resolved.boundary)
    if resolved.enabled and (context is None or not _source_window_supported(context, resolved)):
        raise RenderError("enabled transition has no supported timeline boundary")
    graph, expected_duration, video_label = _filter_graph(resolved, context, source_info.has_audio)
    grading_applied = False
    motion_applied = False
    motion_reason = "not requested"
    tail: list[str] = []
    if include_motion:
        try:
            motion_decision = dynamic_motion.decision_from_plan(plan)
        except dynamic_motion.DecisionError as exc:
            raise RenderError(f"invalid motion metadata on plan: {exc}") from exc
        if motion_decision is not None and motion_decision.enabled and not motion_decision.rejected:
            motion_chain = dynamic_motion.motion_filter(motion_decision)
            if motion_chain and motion_decision.end <= expected_duration + 1e-6:
                tail.append(motion_chain)
                motion_applied = True
                motion_reason = "applied to transition window"
            else:
                motion_reason = "motion window exceeds transition output"
    if include_grading:
        try:
            grade_decision = cinematic_grade.decision_from_plan(plan)
        except cinematic_grade.DecisionError as exc:
            raise RenderError(f"invalid grading metadata on plan: {exc}") from exc
        if grade_decision is not None and grade_decision.enabled and not grade_decision.rejected:
            grade_chain = cinematic_grade.grading_filter(grade_decision)
            if grade_chain:
                tail.append(grade_chain)
                grading_applied = True
    if tail:
        graph += f";[basev]{','.join(tail)}[outv]"
        video_label = "[outv]"

    temporary = engine.resolve_output_path(
        source_path,
        f".{final_path.stem}.{uuid.uuid4().hex}.partial.mp4",
        data_root=data_root,
        create_parent=True,
    )
    threads = max(1, min(4, int(plan.processing.threads or 2)))
    started = time.perf_counter()
    last_error = "no encoder attempt completed"
    published = False
    audio_mode = "none"
    encoder_used = "unknown"
    try:
        for encoder_args in encoders.h264(cq=plan.render.crf, x264_preset=plan.render.preset):
            audio_modes = [["-c:a", "copy"], ["-c:a", "aac", "-b:a", "128k"]] if source_info.has_audio else [[]]
            for audio_args in audio_modes:
                command = [
                    "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                    "-i", str(source_path), "-filter_complex", graph, "-map", video_label,
                ]
                if source_info.has_audio:
                    command += ["-map", "[outa]"]
                command += [
                    *audio_args,
                    *encoder_args,
                    "-pix_fmt", plan.render.pixel_format,
                    "-threads", str(threads),
                    "-movflags", "+faststart",
                    str(temporary),
                ]
                try:
                    result = subprocess.run(
                        command, capture_output=True, text=True, timeout=timeout,
                        stdin=subprocess.DEVNULL,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    last_error = str(exc)
                    continue
                if result.returncode != 0:
                    last_error = (result.stderr or "ffmpeg failed").strip()[-2000:]
                    if temporary.exists():
                        temporary.unlink()
                    continue
                if not temporary.is_file() or temporary.stat().st_size <= 0:
                    last_error = "ffmpeg produced no output file"
                    continue
                audio_mode = "copy" if audio_args and audio_args[1] == "copy" else ("aac" if audio_args else "none")
                encoder_used = encoder_args[1] if len(encoder_args) > 1 else "unknown"
                published = True
                break
            if published:
                break
        if not published:
            raise RenderError(last_error)

        output_info = media_probe.probe_media(temporary, timeout=timeout)
        probe_issues = _probe_checks(expected_duration, source_info, output_info)
        if probe_issues:
            raise RenderError("output validation failed: " + "; ".join(probe_issues))
        decode = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(temporary), "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
        if decode.returncode != 0:
            raise RenderError("output failed full decode validation: " + (decode.stderr or "").strip()[-1000:])

        before_metrics = _frame_metrics(source_path, timeout=timeout)
        after_metrics = _frame_metrics(temporary, timeout=timeout)
        flags: list[str] = []
        black_limit = 0.50 if resolved.kind in ("fade_black", "flash") else 0.25
        if after_metrics["black_frame_fraction"] > black_limit:
            flags.append("unexpected black frames")
        if after_metrics["border_black"] > before_metrics["border_black"] + 0.15:
            flags.append("black border increased")
        if after_metrics["max_frame_delta"] > 100.0 and resolved.kind not in ("whip", "blur", "flash"):
            flags.append("abrupt visual discontinuity")

        elapsed = time.perf_counter() - started
        temporary.replace(final_path)
        return {
            "source": str(source_path),
            "output": str(final_path),
            "plan_id": plan.id,
            "transition_id": resolved.id,
            "profile": resolved.profile,
            "kind": resolved.kind,
            "direction": resolved.direction,
            "xfade": resolved.xfade,
            "parameters": resolved.to_dict(),
            "filter_complex": graph,
            "xfade_filter": transition_filter(resolved),
            "encoder": encoder_used,
            "audio_mode": audio_mode,
            "grading_applied": grading_applied,
            "motion_applied": motion_applied,
            "motion_reason": motion_reason,
            "elapsed_seconds": _r(elapsed),
            "expected_duration": _r(expected_duration),
            "output_duration": output_info.duration,
            "input_resolution": [source_info.video_width, source_info.video_height],
            "output_resolution": [output_info.video_width, output_info.video_height],
            "input_aspect": _r(source_info.video_width / float(source_info.video_height)),
            "output_aspect": _r(output_info.video_width / float(output_info.video_height)),
            "input_fps": source_info.video_frame_rate,
            "output_fps": output_info.video_frame_rate,
            "input_has_audio": source_info.has_audio,
            "output_has_audio": output_info.has_audio,
            "input_frame_metrics": before_metrics,
            "output_frame_metrics": after_metrics,
            "quality_flags": flags,
            "boundary_context": (
                {"left": context[0].id, "right": context[1].id,
                 "left_source_end": context[0].source_end, "right_source_start": context[1].source_start}
                if context is not None else None
            ),
            "full_decode_validated": True,
        }
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
