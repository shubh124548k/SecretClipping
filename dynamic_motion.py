"""Isolated smooth dynamic camera motion for already-generated clips.

Phase 3 extends the Phase 1 post-clip foundation without modifying it. It samples a
few frames with the existing OpenCV/NumPy stack, produces restrained validated motion
decisions, and renders through a bounded FFmpeg boundary that never writes to the source.
Transitions, speed ramps, impact effects, flashes, shake and motion blur are deliberately
out of scope for this phase.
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
import encoders
import media_probe
import postclip_engine as engine
import storage

MOTION_VERSION = 1
MOTION_KEY = "postclip_motion"
PROFILES = frozenset({"auto", "subtle", "drift", "zoom", "off"})
KINDS = frozenset({
    "none", "zoom_in", "zoom_out", "pan_left", "pan_right", "pan_up", "pan_down",
    "push_in", "pull_out",
})
EASINGS = frozenset({"linear", "ease_in", "ease_out", "ease_in_out"})
MAX_SAMPLES = 12
ANALYSIS_SIDE = 320
MIN_MOTION_SECONDS = 0.8
MIN_SAFE_CLIP_SECONDS = 1.5
MAX_SCALE = 1.08

_CORE_MODES = {
    "none": "none",
    "zoom_in": "zoom_in",
    "zoom_out": "zoom_out",
    "pan_left": "pan_left",
    "pan_right": "pan_right",
    "pan_up": "pan_left",
    "pan_down": "pan_right",
    "push_in": "push_in",
    "pull_out": "pull_out",
}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


class MotionError(engine.PostClipError):
    """Base class for explicit Phase 3 failures."""


class AnalysisError(MotionError):
    """Raised when representative frames cannot be analysed safely."""


class DecisionError(MotionError, ValueError):
    """Raised for invalid or unsafe motion decisions."""


class RenderError(MotionError):
    """Raised when a motion render cannot be completed and validated."""


def _r(value: float) -> float:
    return round(float(value), 4)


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
class MotionStats:
    """JSON-safe frame/motion summary; never stores full frames."""

    source: str
    width: int
    height: int
    duration: float
    fps: float
    samples: int
    luma_mean: float
    luma_std: float
    edge_mean: float
    edge_p95: float
    diff_mean: float
    diff_p95: float
    scene_changes: int
    drift_x: float
    drift_y: float
    stability: float
    activity_center: float
    activity_left: float
    activity_right: float
    activity_top: float
    activity_bottom: float
    safe_margin_x: float
    safe_margin_y: float
    direction_x: float
    direction_y: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "MotionStats":
        data = _mapping(value, "motion_stats")
        names = tuple(cls.__dataclass_fields__)
        _keys(data, set(names), "motion_stats", names)
        values: dict[str, Any] = {}
        for name in names:
            raw = data[name]
            if name == "source":
                values[name] = _text(raw, "motion_stats.source", 1000)
            elif name in ("width", "height", "samples", "scene_changes"):
                values[name] = int(_finite(raw, f"motion_stats.{name}"))
            else:
                values[name] = _finite(raw, f"motion_stats.{name}")
        return cls(**values)


def _region_ratio(edges: np.ndarray, y0: int, y1: int, x0: int, x1: int) -> float:
    if y1 <= y0 or x1 <= x0:
        return 0.0
    return float(np.mean(edges[y0:y1, x0:x1] > 0))


def analyze_clip(path: Any, samples: int = 10, timeout: float = 20.0) -> MotionStats:
    """Probe and sample representative frames without loading the whole clip into RAM."""
    try:
        source = storage.validate_within_project(Path(path), "motion source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"motion source is missing: {source}")
    try:
        count = int(samples)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnalysisError("samples must be a whole number") from exc
    count = max(3, min(MAX_SAMPLES, count))
    try:
        info = media_probe.probe_media(source, timeout=timeout)
    except media_probe.MediaProbeError as exc:
        raise AnalysisError(str(exc)) from exc
    if not info.has_video or info.video_width <= 0 or info.video_height <= 0 or info.duration <= 0:
        raise AnalysisError("motion source has no usable video stream or duration")

    scale = min(1.0, ANALYSIS_SIDE / float(max(info.video_width, info.video_height)))
    size = (max(2, int(info.video_width * scale)), max(2, int(info.video_height * scale)))
    margin = min(0.15, info.duration * 0.05)
    usable = info.duration - 2 * margin
    timestamps = [margin + usable * index / (count - 1) for index in range(count)]

    capture = cv2.VideoCapture(str(source))
    if not capture.isOpened():
        raise AnalysisError("OpenCV could not open the motion source")
    frames: list[np.ndarray] = []
    try:
        for stamp in timestamps:
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if ok and frame is not None and getattr(frame, "size", 0):
                small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
                frames.append(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
        if len(frames) < 3:
            capture.set(cv2.CAP_PROP_POS_MSEC, 0.0)
            step = max(0.05, info.duration / count)
            next_stamp = 0.0
            index = 0
            while len(frames) < count and index < 2000:
                ok, frame = capture.read()
                if not ok or frame is None:
                    break
                if float(index) / max(info.video_frame_rate or 30.0, 1.0) >= next_stamp:
                    small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
                    frames.append(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
                    next_stamp += step
                index += 1
    finally:
        capture.release()
    if len(frames) < 3:
        raise AnalysisError("could not sample at least three usable frames")

    luma_chunks: list[np.ndarray] = []
    edge_values: list[float] = []
    activity: dict[str, list[float]] = {
        "center": [], "left": [], "right": [], "top": [], "bottom": [],
    }
    diffs: list[float] = []
    diff_p95s: list[float] = []
    shifts: list[tuple[float, float]] = []
    scene_changes = 0
    height, width = frames[0].shape

    for gray in frames:
        luma_chunks.append(gray.astype(np.float32).ravel())
        edges = cv2.Canny(gray, 50, 140)
        ratio = float(np.mean(edges > 0))
        edge_values.append(ratio)
        h1, h2 = height // 4, height * 3 // 4
        w1, w2 = width // 4, width * 3 // 4
        t2 = height // 3
        b1 = height * 2 // 3
        activity["center"].append(_region_ratio(edges, h1, h2, w1, w2))
        activity["left"].append(_region_ratio(edges, 0, height, 0, width // 3))
        activity["right"].append(_region_ratio(edges, 0, height, width * 2 // 3, width))
        activity["top"].append(_region_ratio(edges, 0, t2, 0, width))
        activity["bottom"].append(_region_ratio(edges, b1, height, 0, width))

    window = cv2.createHanningWindow((width, height), cv2.CV_32F)
    for previous, current in zip(frames, frames[1:]):
        delta = cv2.absdiff(previous, current)
        diffs.append(float(np.mean(delta)))
        diff_p95s.append(float(np.percentile(delta, 95)))
        if diffs[-1] > 35.0 and diff_p95s[-1] > 105.0:
            scene_changes += 1
        try:
            shift, response = cv2.phaseCorrelate(
                previous.astype(np.float32), current.astype(np.float32), window
            )
            if response > 0.12:
                shifts.append((float(shift[0]) / float(width), float(shift[1]) / float(height)))
        except cv2.error:
            pass

    luma = np.concatenate(luma_chunks)
    edge_array = np.asarray(edge_values)
    diff_array = np.asarray(diffs) if diffs else np.zeros(1, dtype=np.float64)
    drift_x = float(np.mean([item[0] for item in shifts])) if shifts else 0.0
    drift_y = float(np.mean([item[1] for item in shifts])) if shifts else 0.0
    stability = _clamp(1.0 - float(np.mean(diff_array)) / 70.0 - (abs(drift_x) + abs(drift_y)) * 8.0, 0.0, 1.0)
    left = float(np.mean(activity["left"]))
    right = float(np.mean(activity["right"]))
    top = float(np.mean(activity["top"]))
    bottom = float(np.mean(activity["bottom"]))
    safe_margin_x = _clamp(0.012 - max(left, right) * 0.04, 0.002, 0.012)
    safe_margin_y = _clamp(0.012 - max(top, bottom) * 0.04, 0.002, 0.012)
    direction_x = _clamp(right - left, -1.0, 1.0)
    direction_y = _clamp(bottom - top, -1.0, 1.0)

    return MotionStats(
        source=str(source.resolve()),
        width=int(info.video_width),
        height=int(info.video_height),
        duration=_r(info.duration),
        fps=_r(info.video_frame_rate),
        samples=len(frames),
        luma_mean=_r(np.mean(luma)),
        luma_std=_r(np.std(luma)),
        edge_mean=_r(np.mean(edge_array)),
        edge_p95=_r(np.percentile(edge_array, 95)),
        diff_mean=_r(np.mean(diff_array)),
        diff_p95=_r(np.mean(diff_p95s)),
        scene_changes=scene_changes,
        drift_x=_r(drift_x),
        drift_y=_r(drift_y),
        stability=_r(stability),
        activity_center=_r(float(np.mean(activity["center"]))),
        activity_left=_r(left),
        activity_right=_r(right),
        activity_top=_r(top),
        activity_bottom=_r(bottom),
        safe_margin_x=_r(safe_margin_x),
        safe_margin_y=_r(safe_margin_y),
        direction_x=_r(direction_x),
        direction_y=_r(direction_y),
    )


@dataclass(frozen=True)
class MotionDecision:
    """Validated, inspectable motion values for one clip."""

    profile: str
    kind: str
    easing: str
    enabled: bool
    rejected: bool
    duration: float
    fps: float
    width: int
    height: int
    start: float
    end: float
    scale_start: float
    scale_end: float
    x_start: float
    x_end: float
    y_start: float
    y_end: float
    intensity: float
    safe_margin_x: float
    safe_margin_y: float
    reasons: tuple[str, ...] = ()
    analysis: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        data["motion_version"] = MOTION_VERSION
        return data

    def core_camera(self) -> engine.CameraMotion:
        """Map the extended decision into the existing Phase 1 camera fields."""
        if not self.enabled or self.rejected or self.kind == "none":
            return engine.CameraMotion(enabled=False, mode="none")
        return engine.CameraMotion(
            enabled=True,
            mode=_CORE_MODES[self.kind],
            scale_start=self.scale_start,
            scale_end=self.scale_end,
            x_start=self.x_start,
            x_end=self.x_end,
            y_start=self.y_start,
            y_end=self.y_end,
            easing=self.easing,
        )

    @classmethod
    def from_mapping(cls, value: Any) -> "MotionDecision":
        data = _mapping(value, "motion_decision")
        names = set(cls.__dataclass_fields__)
        _keys(data, names | {"motion_version"}, "motion_decision", tuple(cls.__dataclass_fields__))
        version = int(_finite(data.get("motion_version", MOTION_VERSION), "motion_decision.motion_version"))
        if version != MOTION_VERSION:
            raise DecisionError(f"unsupported motion decision version: {version}")
        reasons = data["reasons"]
        if not isinstance(reasons, (list, tuple)):
            raise DecisionError("motion_decision.reasons must be a list")
        analysis = data["analysis"]
        if not isinstance(analysis, Mapping):
            raise DecisionError("motion_decision.analysis must be an object")
        values: dict[str, Any] = {}
        for name in cls.__dataclass_fields__:
            raw = data[name]
            if name in ("profile", "kind", "easing"):
                values[name] = _text(raw, f"motion_decision.{name}", 80)
            elif name in ("enabled", "rejected"):
                values[name] = _bool(raw, f"motion_decision.{name}")
            elif name == "reasons":
                values[name] = tuple(_text(item, "motion_decision.reason", 300) for item in reasons)
            elif name == "analysis":
                values[name] = dict(analysis)
            elif name in ("width", "height"):
                values[name] = int(_finite(raw, f"motion_decision.{name}"))
            else:
                values[name] = _finite(raw, f"motion_decision.{name}")
        decision = cls(**values)
        issues = validate_motion_decision(decision)
        if issues:
            raise DecisionError("invalid motion decision: " + "; ".join(issues))
        return decision


def ease(progress: float, easing: str) -> float:
    """Return a bounded easing factor for a normalized 0..1 progress value."""
    if easing not in EASINGS:
        raise DecisionError(f"unsupported easing: {easing}")
    p = _clamp(progress, 0.0, 1.0)
    if easing == "linear":
        return p
    if easing == "ease_in":
        return p * p
    if easing == "ease_out":
        return 1.0 - (1.0 - p) * (1.0 - p)
    return p * p * (3.0 - 2.0 * p)


def motion_at(decision: MotionDecision, time_seconds: float) -> tuple[float, float, float]:
    """Return (scale, center_x, center_y) at a time; holds outside the motion window."""
    if not decision.enabled or decision.rejected or decision.kind == "none":
        return 1.0, 0.5, 0.5
    if time_seconds <= decision.start:
        return decision.scale_start, decision.x_start, decision.y_start
    if time_seconds >= decision.end:
        return decision.scale_end, decision.x_end, decision.y_end
    span = decision.end - decision.start
    if span <= 0:
        return decision.scale_start, decision.x_start, decision.y_start
    factor = ease((time_seconds - decision.start) / span, decision.easing)
    scale = decision.scale_start + (decision.scale_end - decision.scale_start) * factor
    raw_x = decision.x_start + (decision.x_end - decision.x_start) * factor
    raw_y = decision.y_start + (decision.y_end - decision.y_start) * factor
    if decision.kind in ("push_in", "pull_out"):
        crop_margin = max(0.0, 0.5 - 0.5 / max(scale, 1.0))
        final_margin = 0.5 - 0.5 / max(decision.scale_start, decision.scale_end)
        available_x = max(0.0, final_margin - decision.safe_margin_x)
        available_y = max(0.0, final_margin - decision.safe_margin_y)
        ratio_x = _clamp((crop_margin - decision.safe_margin_x) / available_x, 0.0, 1.0) if available_x > 0 else 0.0
        ratio_y = _clamp((crop_margin - decision.safe_margin_y) / available_y, 0.0, 1.0) if available_y > 0 else 0.0
        raw_x = 0.5 + (raw_x - 0.5) * ratio_x
        raw_y = 0.5 + (raw_y - 0.5) * ratio_y
    return scale, raw_x, raw_y


def sample_motion(decision: MotionDecision, samples: int = 32) -> tuple[tuple[float, float, float, float], ...]:
    """Sample the continuous motion path for validation and logging."""
    count = max(2, int(samples))
    if decision.end <= decision.start:
        return tuple(
            (decision.start, decision.scale_start, decision.x_start, decision.y_start)
            for _ in range(count)
        )
    result: list[tuple[float, float, float, float]] = []
    for index in range(count):
        stamp = decision.start + (decision.end - decision.start) * index / (count - 1)
        scale, x, y = motion_at(decision, stamp)
        result.append((stamp, scale, x, y))
    return tuple(result)


def _center_limit(scale: float, safe_margin: float) -> float:
    crop_margin = 0.5 - 0.5 / max(scale, 1.0)
    return max(0.0, crop_margin - max(safe_margin, 0.0))


def continuity_metrics(decision: MotionDecision, samples: int = 32) -> dict[str, float]:
    """Report the largest per-step change along the sampled path."""
    points = sample_motion(decision, samples)
    scale_step = max(abs(b[1] - a[1]) for a, b in zip(points, points[1:])) if len(points) > 1 else 0.0
    x_step = max(abs(b[2] - a[2]) for a, b in zip(points, points[1:])) if len(points) > 1 else 0.0
    y_step = max(abs(b[3] - a[3]) for a, b in zip(points, points[1:])) if len(points) > 1 else 0.0
    return {
        "max_scale_step": _r(scale_step),
        "max_x_step": _r(x_step),
        "max_y_step": _r(y_step),
        "samples": len(points),
    }


def validate_motion_decision(decision: MotionDecision) -> tuple[str, ...]:
    """Return all safety issues; an empty tuple means the decision is renderable."""
    issues: list[str] = []
    if decision.profile not in PROFILES:
        issues.append("unsupported motion profile")
    if decision.kind not in KINDS:
        issues.append("unsupported motion kind")
    if decision.easing not in EASINGS:
        issues.append("unsupported easing")
    if decision.duration <= 0 or decision.fps <= 0:
        issues.append("duration and fps must be positive")
    if decision.width <= 0 or decision.height <= 0:
        issues.append("dimensions must be positive numbers")
    elif decision.enabled and (decision.width % 2 or decision.height % 2):
        issues.append("motion dimensions must be even numbers")
    if decision.start < 0 or decision.end <= decision.start:
        issues.append("invalid motion time range")
    elif decision.end > decision.duration + 1e-6:
        issues.append("motion time range exceeds clip duration")
    elif decision.enabled and (decision.end - decision.start) < MIN_MOTION_SECONDS:
        issues.append("motion window is too short")
    for value, low, high, label in (
        (decision.scale_start, 1.0, MAX_SCALE, "scale_start"),
        (decision.scale_end, 1.0, MAX_SCALE, "scale_end"),
        (decision.x_start, 0.0, 1.0, "x_start"),
        (decision.x_end, 0.0, 1.0, "x_end"),
        (decision.y_start, 0.0, 1.0, "y_start"),
        (decision.y_end, 0.0, 1.0, "y_end"),
        (decision.intensity, 0.0, 1.0, "intensity"),
        (decision.safe_margin_x, 0.0, 0.05, "safe_margin_x"),
        (decision.safe_margin_y, 0.0, 0.05, "safe_margin_y"),
    ):
        if not math.isfinite(value) or value < low or value > high:
            issues.append(f"{label} is outside its safe range")
    if decision.rejected and decision.enabled:
        issues.append("a rejected decision cannot remain enabled")
    if decision.kind == "none":
        if decision.enabled:
            issues.append("no-motion decisions cannot be enabled")
        if any(abs(value - target) > 1e-6 for value, target in (
            (decision.scale_start, 1.0), (decision.scale_end, 1.0),
            (decision.x_start, 0.5), (decision.x_end, 0.5),
            (decision.y_start, 0.5), (decision.y_end, 0.5),
        )):
            issues.append("no-motion decisions must remain neutral")
    else:
        delta_scale = decision.scale_end - decision.scale_start
        if decision.kind in ("zoom_in", "push_in") and delta_scale < 0.002:
            issues.append("zoom-in motion has no positive scale change")
        if decision.kind in ("zoom_out", "pull_out") and delta_scale > -0.002:
            issues.append("zoom-out motion has no negative scale change")
        if decision.kind in ("pan_left", "pan_up") and delta_scale != 0.0 and abs(delta_scale) > 0.002:
            issues.append("pan motion must keep a constant scale")
        if decision.kind in ("pan_right", "pan_down") and abs(delta_scale) > 0.002:
            issues.append("pan motion must keep a constant scale")
        if decision.kind == "pan_left" and decision.x_end >= decision.x_start - 0.001:
            issues.append("pan-left direction is invalid")
        if decision.kind == "pan_right" and decision.x_end <= decision.x_start + 0.001:
            issues.append("pan-right direction is invalid")
        if decision.kind == "pan_up" and decision.y_end >= decision.y_start - 0.001:
            issues.append("pan-up direction is invalid")
        if decision.kind == "pan_down" and decision.y_end <= decision.y_start + 0.001:
            issues.append("pan-down direction is invalid")

    try:
        points = sample_motion(decision, 33)
        for _, scale, x, y in points:
            if abs(x - 0.5) > _center_limit(scale, decision.safe_margin_x) + 1e-6:
                issues.append("horizontal crop boundary violates the safe margin")
                break
            if abs(y - 0.5) > _center_limit(scale, decision.safe_margin_y) + 1e-6:
                issues.append("vertical crop boundary violates the safe margin")
                break
        metrics = continuity_metrics(decision)
        if metrics["max_scale_step"] > 0.02 or metrics["max_x_step"] > 0.02 or metrics["max_y_step"] > 0.02:
            issues.append("motion interpolation is not continuous")
    except (ArithmeticError, DecisionError, TypeError, ValueError) as exc:
        issues.append(f"motion path could not be validated: {exc}")
    return tuple(issues)


def _summary(stats: MotionStats) -> dict[str, Any]:
    return {
        "samples": stats.samples,
        "duration": stats.duration,
        "fps": stats.fps,
        "edge_mean": stats.edge_mean,
        "diff_mean": stats.diff_mean,
        "stability": stats.stability,
        "scene_changes": stats.scene_changes,
        "drift_x": stats.drift_x,
        "drift_y": stats.drift_y,
        "safe_margin_x": stats.safe_margin_x,
        "safe_margin_y": stats.safe_margin_y,
        "direction_x": stats.direction_x,
        "direction_y": stats.direction_y,
    }


def _no_motion(profile: str, stats: MotionStats, reasons: tuple[str, ...], rejected: bool) -> MotionDecision:
    return MotionDecision(
        profile=profile, kind="none", easing="linear", enabled=False, rejected=rejected,
        duration=stats.duration, fps=stats.fps, width=stats.width, height=stats.height,
        start=0.0, end=stats.duration,
        scale_start=1.0, scale_end=1.0, x_start=0.5, x_end=0.5, y_start=0.5, y_end=0.5,
        intensity=0.0, safe_margin_x=stats.safe_margin_x, safe_margin_y=stats.safe_margin_y,
        reasons=reasons, analysis=_summary(stats),
    )


def decide_motion(stats: MotionStats | Mapping[str, Any], profile: str = "auto") -> MotionDecision:
    """Choose restrained motion from sampled-frame evidence, or explicitly choose none."""
    if not isinstance(stats, MotionStats):
        stats = MotionStats.from_mapping(stats)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported motion profile: {profile}")
    if profile == "off":
        return _no_motion(profile, stats, ("motion disabled by profile",), False)
    if stats.samples < 3 or stats.duration < MIN_SAFE_CLIP_SECONDS:
        return _no_motion(profile, stats, ("clip is too short for safe motion",), True)
    if stats.scene_changes >= 2:
        return _no_motion(profile, stats, ("abrupt scene changes detected",), True)
    if stats.diff_mean > 32.0 or stats.stability < 0.45:
        return _no_motion(profile, stats, ("unstable visual activity",), True)
    if abs(stats.drift_x) > 0.02 or abs(stats.drift_y) > 0.02:
        return _no_motion(profile, stats, ("existing camera motion is already strong",), True)
    if min(stats.safe_margin_x, stats.safe_margin_y) < 0.003:
        return _no_motion(profile, stats, ("important content is too close to frame edges",), True)

    reasons: list[str] = []
    vertical = stats.height > stats.width
    busy = stats.edge_mean > 0.20 or stats.diff_mean > 16.0
    intensity = _clamp(0.58 - stats.edge_mean * 1.2 - stats.diff_mean / 90.0, 0.18, 0.60)
    if vertical:
        intensity *= 0.85
    if profile == "subtle":
        intensity *= 0.70
    reasons.append("busy composition: reduced motion" if busy else "stable composition: gentle motion")
    intensity = _r(_clamp(intensity, 0.12, 0.60))
    amplitude = _r(_clamp(0.012 + intensity * 0.045, 0.015, 0.055))
    if vertical:
        amplitude = _r(amplitude * 0.85)

    limit_x = _center_limit(1.0 + amplitude, stats.safe_margin_x)
    limit_y = _center_limit(1.0 + amplitude, stats.safe_margin_y)
    offset_x = _clamp(stats.direction_x * limit_x * 0.75, -limit_x, limit_x)
    offset_y = _clamp(stats.direction_y * limit_y * 0.75, -limit_y, limit_y)

    if profile == "zoom":
        kind = "zoom_in" if stats.luma_mean < 165.0 else "zoom_out"
    elif profile == "drift":
        if limit_y > 0.003 and abs(stats.direction_y) >= abs(stats.direction_x):
            kind = "pan_down" if stats.direction_y >= 0 else "pan_up"
        else:
            kind = "pan_right" if stats.direction_x >= 0 else "pan_left"
    elif profile == "subtle":
        kind = "zoom_in"
    else:
        if stats.diff_mean < 6.0 and stats.stability > 0.78:
            kind = "zoom_in"
            reasons.append("static footage: gentle zoom")
        elif limit_y > 0.003 and abs(stats.direction_y) > abs(stats.direction_x) * 1.3:
            kind = "pan_down" if stats.direction_y >= 0 else "pan_up"
            reasons.append("vertical composition bias: restrained vertical drift")
        elif abs(stats.direction_x) > 0.02 and limit_x > 0.003:
            kind = "pan_right" if stats.direction_x > 0 else "pan_left"
            reasons.append("composition bias: restrained horizontal drift")
        else:
            kind = "push_in"
            reasons.append("mixed composition: combined zoom and drift")

    neutral = MotionDecision(
        profile=profile, kind=kind, easing="ease_in_out", enabled=True, rejected=False,
        duration=stats.duration, fps=stats.fps, width=stats.width, height=stats.height,
        start=0.0, end=stats.duration, scale_start=1.0, scale_end=1.0,
        x_start=0.5, x_end=0.5, y_start=0.5, y_end=0.5,
        intensity=intensity, safe_margin_x=stats.safe_margin_x, safe_margin_y=stats.safe_margin_y,
        reasons=tuple(reasons), analysis=_summary(stats),
    )

    if kind in ("zoom_in", "zoom_out"):
        scale_start, scale_end = 1.0, 1.0 + amplitude
        if kind == "zoom_out":
            scale_start, scale_end = scale_end, 1.0
        x_start = x_end = 0.5
        y_start = y_end = 0.5
    elif kind in ("pan_left", "pan_right", "pan_up", "pan_down"):
        scale_start = scale_end = 1.0 + amplitude
        x_start = x_end = 0.5
        y_start = y_end = 0.5
        if kind in ("pan_left", "pan_right"):
            amount = max(abs(offset_x), min(limit_x, 0.004))
            if kind == "pan_left":
                x_start, x_end = 0.5 + amount * 0.5, 0.5 - amount * 0.5
            else:
                x_start, x_end = 0.5 - amount * 0.5, 0.5 + amount * 0.5
        else:
            amount = max(abs(offset_y), min(limit_y, 0.004))
            if kind == "pan_up":
                y_start, y_end = 0.5 + amount * 0.5, 0.5 - amount * 0.5
            else:
                y_start, y_end = 0.5 - amount * 0.5, 0.5 + amount * 0.5
    else:
        scale_start, scale_end = 1.0, 1.0 + amplitude
        if kind == "pull_out":
            scale_start, scale_end = scale_end, 1.0
        target_x = _clamp(0.5 + offset_x, 0.5 - limit_x, 0.5 + limit_x)
        target_y = _clamp(0.5 + offset_y, 0.5 - limit_y, 0.5 + limit_y)
        if kind == "pull_out":
            x_start, y_start = target_x, target_y
            x_end, y_end = 0.5, 0.5
        else:
            x_start, y_start = 0.5, 0.5
            x_end, y_end = target_x, target_y

    decision = replace(
        neutral,
        scale_start=_r(scale_start), scale_end=_r(scale_end),
        x_start=_r(x_start), x_end=_r(x_end),
        y_start=_r(y_start), y_end=_r(y_end),
    )
    issues = validate_motion_decision(decision)
    if issues:
        return _no_motion(profile, stats, ("adaptive values exceeded safety limits",), True)
    return decision


def apply_to_plan(plan: engine.EditPlan, decision: MotionDecision) -> engine.EditPlan:
    """Attach a validated decision to a copy of the Phase 1 plan."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    issues = validate_motion_decision(decision)
    if issues:
        raise DecisionError("invalid motion decision: " + "; ".join(issues))
    metadata = dict(plan.metadata)
    metadata[MOTION_KEY] = decision.to_dict()
    updated = replace(
        plan,
        decisions=replace(plan.decisions, camera=decision.core_camera()),
        metadata=metadata,
    )
    engine.require_valid_plan(updated)
    return updated


def decision_from_plan(plan: engine.EditPlan) -> MotionDecision | None:
    """Read and cross-check motion metadata against the Phase 1 camera fields."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    raw = plan.metadata.get(MOTION_KEY)
    if raw is None:
        return None
    decision = MotionDecision.from_mapping(raw)
    if decision.core_camera() != plan.decisions.camera:
        raise DecisionError("motion metadata does not match plan camera fields")
    return decision


def _num(value: float) -> str:
    return f"{float(value):.8f}"


def _progress_expression(start_frame: int, end_frame: int) -> str:
    span = max(1, end_frame - start_frame)
    return f"(min(max((on-{start_frame})/{span},0),1))"


def _eased_expression(progress: str, easing: str) -> str:
    if easing == "linear":
        return progress
    if easing == "ease_in":
        return f"({progress}*{progress})"
    if easing == "ease_out":
        return f"(1-(1-{progress})*(1-{progress}))"
    return f"({progress}*{progress}*(3-2*{progress}))"


def _factor_expression(decision: MotionDecision, total_frames: int) -> str:
    """Eased 0..1 factor with hold before/after the motion window."""
    fps = decision.fps
    start_frame = max(0, min(total_frames - 1, int(round(decision.start * fps))))
    end_frame = max(start_frame + 1, min(total_frames - 1, int(round(decision.end * fps))))
    factor = _eased_expression(_progress_expression(start_frame, end_frame), decision.easing)
    if start_frame <= 0 and end_frame >= total_frames - 1:
        return factor
    return f"if(lt(on,{start_frame}),0,if(gt(on,{end_frame}),1,{factor}))"


def _window_expression(
    decision: MotionDecision, start_value: float, end_value: float,
    total_frames: int,
) -> str:
    factor = _factor_expression(decision, total_frames)
    return f"({_num(start_value)}+({_num(end_value)}-{_num(start_value)})*{factor})"


def _safe_center_expression(decision: MotionDecision, start_value: float, end_value: float,
                            total_frames: int, axis: str) -> str:
    """Position expression whose offset never exceeds the current safe crop margin."""
    factor = _factor_expression(decision, total_frames)
    base = f"({_num(start_value)}+({_num(end_value)}-{_num(start_value)})*{factor})"
    if decision.kind not in ("push_in", "pull_out"):
        return base
    safe = decision.safe_margin_x if axis == "x" else decision.safe_margin_y
    final_margin = 0.5 - 0.5 / max(decision.scale_start, decision.scale_end)
    available = max(0.0, final_margin - safe)
    if available <= 0:
        return "0.5"
    ratio = f"(min(max((0.5-0.5/zoom-{_num(safe)})/{_num(available)},0),1))"
    return f"(0.5+({base}-0.5)*{ratio})"


def motion_filter(decision: MotionDecision) -> str:
    """Build the bounded zoompan filter; no motion returns an empty chain."""
    issues = validate_motion_decision(decision)
    if issues:
        raise DecisionError("invalid motion decision: " + "; ".join(issues))
    if not decision.enabled or decision.rejected or decision.kind == "none":
        return ""
    total_frames = max(2, int(round(decision.duration * decision.fps)))
    zoom = _window_expression(decision, decision.scale_start, decision.scale_end, total_frames)
    center_x = _safe_center_expression(decision, decision.x_start, decision.x_end, total_frames, "x")
    center_y = _safe_center_expression(decision, decision.y_start, decision.y_end, total_frames, "y")
    x_expr = f"min(max(({center_x})*iw-iw/zoom/2,0),iw-iw/zoom)"
    y_expr = f"min(max(({center_y})*ih-ih/zoom/2,0),ih-ih/zoom)"
    width = decision.width if decision.width % 2 == 0 else decision.width - 1
    height = decision.height if decision.height % 2 == 0 else decision.height - 1
    return (
        f"zoompan=z='{zoom}':x='{x_expr}':y='{y_expr}'"
        f":d=1:s={max(2, width)}x{max(2, height)}:fps={_num(decision.fps)}"
    )


def _probe_checks(source: media_probe.MediaInfo, output: media_probe.MediaInfo) -> list[str]:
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
    tolerance = max(0.15, source.duration * 0.03)
    if abs(output.duration - source.duration) > tolerance:
        issues.append("output duration changed")
    if output.has_audio != source.has_audio:
        issues.append("audio presence changed")
    return issues


def _border_black_fraction(video: Path, samples: int = 4, timeout: float = 20.0) -> float:
    info = media_probe.probe_media(video, timeout=timeout)
    capture = cv2.VideoCapture(str(video))
    if not capture.isOpened():
        return 1.0
    values: list[float] = []
    try:
        count = max(2, min(samples, MAX_SAMPLES))
        margin = min(0.15, info.duration * 0.05)
        usable = info.duration - 2 * margin
        for index in range(count):
            stamp = margin + usable * index / (count - 1)
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            height, width = gray.shape
            band = max(1, min(height, width) // 50)
            border = np.concatenate((
                gray[:band, :].ravel(), gray[-band:, :].ravel(),
                gray[:, :band].ravel(), gray[:, -band:].ravel(),
            ))
            values.append(float(np.mean(border <= 3)))
    finally:
        capture.release()
    return _r(float(np.mean(values))) if values else 1.0


def render_motion(
    plan: engine.EditPlan,
    decision: MotionDecision | None = None,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
    include_grading: bool = True,
) -> dict[str, Any]:
    """Render explicit validated motion to a separate output, then probe and publish it."""
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise RenderError("no motion decision is attached to the plan")
    issues = validate_motion_decision(resolved)
    if issues:
        raise RenderError("invalid motion decision: " + "; ".join(issues))
    engine.require_valid_plan(plan, verify_source=True)
    intent = engine.prepare_render(plan, name=output_name, data_root=data_root, allow_overwrite=allow_overwrite)
    source_path = Path(intent.source_path)
    final_path = Path(intent.output_path)
    source_info = media_probe.probe_media(source_path, timeout=timeout)
    if not source_info.has_video or source_info.video_width <= 0 or source_info.video_height <= 0:
        raise RenderError("source video stream is unusable")

    temporary = engine.resolve_output_path(
        source_path,
        f".{final_path.stem}.{uuid.uuid4().hex}.partial.mp4",
        data_root=data_root,
        create_parent=True,
    )
    chains: list[str] = []
    motion_chain = motion_filter(resolved)
    if motion_chain:
        chains.append(motion_chain)
    grading_applied = False
    if include_grading:
        try:
            grade_decision = cinematic_grade.decision_from_plan(plan)
        except cinematic_grade.DecisionError as exc:
            raise RenderError(f"invalid grading metadata on plan: {exc}") from exc
        if grade_decision is not None and grade_decision.enabled and not grade_decision.rejected:
            grade_chain = cinematic_grade.grading_filter(grade_decision)
            if grade_chain:
                chains.append(grade_chain)
                grading_applied = True
    filter_chain = ",".join(chains)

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
                    "-i", str(source_path),
                ]
                if filter_chain:
                    command += ["-vf", filter_chain]
                command += [
                    "-map", "0:v:0", "-map", "0:a:0?",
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
        probe_issues = _probe_checks(source_info, output_info)
        if probe_issues:
            raise RenderError("output validation failed: " + "; ".join(probe_issues))
        decode = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(temporary), "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
        if decode.returncode != 0:
            raise RenderError("output failed full decode validation: " + (decode.stderr or "").strip()[-1000:])

        before = analyze_clip(source_path, samples=6, timeout=timeout)
        after = analyze_clip(temporary, samples=6, timeout=timeout)
        before_border = _border_black_fraction(source_path, timeout=timeout)
        after_border = _border_black_fraction(temporary, timeout=timeout)
        flags: list[str] = []
        if after_border > before_border + 0.15:
            flags.append("black border increased")
        if before.edge_mean > 0.03 and after.edge_mean < before.edge_mean * 0.40:
            flags.append("unexpected loss of detail or crop")
        if after.scene_changes > before.scene_changes + 2:
            flags.append("new abrupt visual changes")
        if abs(after.luma_mean - before.luma_mean) > 30.0:
            flags.append("large brightness shift")

        elapsed = time.perf_counter() - started
        temporary.replace(final_path)
        return {
            "source": str(source_path),
            "output": str(final_path),
            "plan_id": plan.id,
            "profile": resolved.profile,
            "kind": resolved.kind,
            "parameters": resolved.to_dict(),
            "filter": filter_chain,
            "encoder": encoder_used,
            "audio_mode": audio_mode,
            "grading_applied": grading_applied,
            "elapsed_seconds": _r(elapsed),
            "input_duration": source_info.duration,
            "output_duration": output_info.duration,
            "input_resolution": [source_info.video_width, source_info.video_height],
            "output_resolution": [output_info.video_width, output_info.video_height],
            "input_aspect": _r(source_info.video_width / float(source_info.video_height)),
            "output_aspect": _r(output_info.video_width / float(output_info.video_height)),
            "input_fps": source_info.video_frame_rate,
            "output_fps": output_info.video_frame_rate,
            "input_has_audio": source_info.has_audio,
            "output_has_audio": output_info.has_audio,
            "input_stats": before.to_dict(),
            "output_stats": after.to_dict(),
            "border_black_before": before_border,
            "border_black_after": after_border,
            "continuity": continuity_metrics(resolved),
            "quality_flags": flags,
        }
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
