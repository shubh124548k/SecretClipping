"""Isolated Phase 6 professional visual finishing engine for already-generated clips.

This module extends the Phase 1 post-clip architecture without modifying it. It
measures bounded sampled-frame evidence, decides whether any finishing is justified,
and renders explicit validated adjustments through a separate FFmpeg boundary. It
never activates automatically, never writes to a source clip, and does not
reimplement Phase 2 grading, Phase 3 motion, Phase 4 transitions or Phase 5 effects.
"""
from __future__ import annotations

import math
import re
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Mapping

import cv2
import numpy as np

import action_effects
import cinematic_grade
import cinematic_transition
import dynamic_motion
import encoders
import media_probe
import postclip_engine as engine
import storage

FINISH_VERSION = 1
FINISH_KEY = "postclip_finishing"
PROFILES = frozenset({"clean", "cinematic", "action", "none"})
KINDS = frozenset({"none", "sharpen", "vignette", "bloom", "grain"})
ADJUSTMENT_KEYS = {
    "sharpen": frozenset({"amount", "radius", "threshold"}),
    "vignette": frozenset({"angle", "strength", "x", "y"}),
    "bloom": frozenset({"strength", "threshold", "sigma"}),
    "grain": frozenset({"strength", "seed"}),
}
MAX_SAMPLES = 12
ANALYSIS_SIDE = 320
MIN_SAFE_CLIP_SECONDS = 0.8
MIN_SAFE_SIDE = 120
MAX_SHARPEN_AMOUNT = 0.18
MAX_VIGNETTE_STRENGTH = 0.10
MAX_BLOOM_STRENGTH = 0.10
MAX_GRAIN_STRENGTH = 0.05
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_FORBIDDEN_PARAMETERS = frozenset({
    "letterbox", "chromatic", "aberration", "edge", "rgbshift", "halation",
    "exposure", "contrast", "saturation", "temperature", "curves", "colorbalance",
    "eq", "zoom", "pan", "setpts", "atempo", "xfade", "speed", "shake",
    "impact", "flash", "punch", "fade",
})


class FinishingError(engine.PostClipError):
    """Base class for explicit Phase 6 failures."""


class AnalysisError(FinishingError):
    """Raised when representative frames cannot be analysed safely."""


class DecisionError(FinishingError, ValueError):
    """Raised for invalid or unsafe finishing decisions."""


class RenderError(FinishingError):
    """Raised when a finishing render cannot be completed and validated."""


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


def _integer(value: Any, label: str, low: int | None = None, high: int | None = None) -> int:
    number = _finite(value, label)
    if number != int(number):
        raise DecisionError(f"{label} must be a whole number")
    result = int(number)
    if low is not None and result < low:
        raise DecisionError(f"{label} is below its allowed minimum")
    if high is not None and result > high:
        raise DecisionError(f"{label} is above its allowed maximum")
    return result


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


def _json_safe(value: Any, label: str, depth: int = 0) -> None:
    if depth > 10:
        raise DecisionError(f"{label} is too deeply nested")
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, str):
        if len(value) > 1000:
            raise DecisionError(f"{label} is too long")
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DecisionError(f"{label} must be finite")
        return
    if isinstance(value, (list, tuple)):
        if len(value) > 200:
            raise DecisionError(f"{label} has too many entries")
        for index, item in enumerate(value):
            _json_safe(item, f"{label}[{index}]", depth + 1)
        return
    if isinstance(value, Mapping):
        if len(value) > 200:
            raise DecisionError(f"{label} has too many entries")
        for key, item in value.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 80:
                raise DecisionError(f"{label} has an invalid key")
            _json_safe(item, f"{label}.{key}", depth + 1)
        return
    raise DecisionError(f"{label} must be JSON-safe")


@dataclass(frozen=True)
class FinishingStats:
    """Bounded, JSON-safe visual evidence; full frames are never stored."""

    source: str
    width: int
    height: int
    duration: float
    fps: float
    samples: int
    luma_mean: float
    luma_median: float
    luma_std: float
    luma_p05: float
    luma_p95: float
    shadow_fraction: float
    highlight_fraction: float
    clipped_highlight_fraction: float
    black_frame_fraction: float
    saturation_mean: float
    saturation_p95: float
    edge_mean: float
    edge_p95: float
    residual_mean: float
    residual_p95: float
    corner_activity: float
    bottom_activity: float
    center_activity: float
    frame_luma_variability: float
    frame_saturation_variability: float
    diff_mean: float
    diff_p95: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "FinishingStats":
        data = _mapping(value, "finishing_stats")
        names = tuple(cls.__dataclass_fields__)
        _keys(data, set(names), "finishing_stats", names)
        values: dict[str, Any] = {}
        for name in names:
            raw = data[name]
            if name == "source":
                values[name] = _text(raw, "finishing_stats.source", 1000)
            elif name in ("width", "height", "samples"):
                values[name] = _integer(raw, f"finishing_stats.{name}", 0)
            else:
                values[name] = _finite(raw, f"finishing_stats.{name}")
        stats = cls(**values)
        issues = validate_finishing_stats(stats)
        if issues:
            raise DecisionError("invalid finishing stats: " + "; ".join(issues))
        return stats


def validate_finishing_stats(stats: FinishingStats) -> tuple[str, ...]:
    issues: list[str] = []
    if stats.width <= 0 or stats.height <= 0 or stats.duration <= 0 or stats.fps <= 0:
        issues.append("finishing stats have invalid media properties")
    if stats.samples < 3:
        issues.append("finishing stats have too few samples")
    for name in (
        "shadow_fraction", "highlight_fraction", "clipped_highlight_fraction",
        "black_frame_fraction",
    ):
        value = float(getattr(stats, name))
        if not 0.0 <= value <= 1.0:
            issues.append(f"{name} is outside its safe range")
    for name in (
        "luma_mean", "luma_median", "luma_std", "luma_p05", "luma_p95",
        "saturation_mean", "saturation_p95", "edge_mean", "edge_p95",
        "residual_mean", "residual_p95", "corner_activity", "bottom_activity",
        "center_activity", "frame_luma_variability", "frame_saturation_variability",
        "diff_mean", "diff_p95",
    ):
        if float(getattr(stats, name)) < 0:
            issues.append(f"{name} cannot be negative")
    for name in ("edge_mean", "edge_p95", "corner_activity", "bottom_activity", "center_activity"):
        if float(getattr(stats, name)) > 1.0:
            issues.append(f"{name} cannot exceed one")
    return tuple(issues)


def _region_ratio(edges: np.ndarray, y0: int, y1: int, x0: int, x1: int) -> float:
    if y1 <= y0 or x1 <= x0:
        return 0.0
    return float(np.mean(edges[y0:y1, x0:x1] > 0))


def analyze_clip(path: Any, samples: int = 10, timeout: float = 20.0) -> FinishingStats:
    """Probe and sample a bounded set of frames; never load the whole clip into RAM."""
    try:
        source = storage.validate_within_project(Path(path), "finishing source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"finishing source is missing: {source}")
    try:
        count = _integer(samples, "finishing samples", 3, MAX_SAMPLES)
        info = media_probe.probe_media(source, timeout=timeout)
    except (DecisionError, media_probe.MediaProbeError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not info.has_video or info.video_width <= 0 or info.video_height <= 0 or info.duration <= 0:
        raise AnalysisError("finishing source has no usable video stream or duration")

    scale = min(1.0, ANALYSIS_SIDE / float(max(info.video_width, info.video_height)))
    size = (max(2, int(info.video_width * scale)), max(2, int(info.video_height * scale)))
    margin = min(0.15, info.duration * 0.05)
    usable = info.duration - 2.0 * margin
    stamps = [margin + usable * index / max(count - 1, 1) for index in range(count)]

    capture = cv2.VideoCapture(str(source))
    if not capture.isOpened():
        raise AnalysisError("OpenCV could not open the finishing source")
    frames: list[np.ndarray] = []
    try:
        for stamp in stamps:
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if ok and frame is not None and getattr(frame, "size", 0):
                frames.append(cv2.resize(frame, size, interpolation=cv2.INTER_AREA))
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
                    frames.append(cv2.resize(frame, size, interpolation=cv2.INTER_AREA))
                    next_stamp += step
                index += 1
    finally:
        capture.release()
    if len(frames) < 3:
        raise AnalysisError("could not sample at least three usable finishing frames")

    luma_chunks: list[np.ndarray] = []
    residual_chunks: list[np.ndarray] = []
    saturation_chunks: list[np.ndarray] = []
    frame_luma: list[float] = []
    frame_saturation: list[float] = []
    frame_black: list[float] = []
    edge_ratios: list[float] = []
    residual_ratios: list[float] = []
    corner_values: list[float] = []
    bottom_values: list[float] = []
    center_values: list[float] = []
    grays: list[np.ndarray] = []
    for frame in frames:
        gray_u8 = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = gray_u8.astype(np.float32)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        saturation = hsv[:, :, 1].astype(np.float32)
        edges = cv2.Canny(gray_u8, 50, 140)
        blurred = cv2.GaussianBlur(gray_u8, (5, 5), 1.0)
        residual = cv2.absdiff(gray_u8, blurred).astype(np.float32)
        luma_chunks.append(gray.ravel())
        residual_chunks.append(residual.ravel())
        saturation_chunks.append(saturation.ravel())
        grays.append(gray)
        frame_luma.append(float(np.mean(gray)))
        frame_saturation.append(float(np.mean(saturation)))
        frame_black.append(1.0 if float(np.mean(gray)) < 8.0 else 0.0)
        edge_ratios.append(float(np.mean(edges > 0)))
        residual_ratios.append(float(np.mean(residual)))
        height, width = edges.shape
        corners = (
            edges[: height // 4, : width // 4],
            edges[: height // 4, width * 3 // 4 :],
            edges[height * 3 // 4 :, : width // 4],
            edges[height * 3 // 4 :, width * 3 // 4 :],
        )
        corner_values.append(float(np.mean([np.mean(part > 0) for part in corners])))
        bottom_values.append(_region_ratio(edges, height * 2 // 3, height, 0, width))
        center_values.append(_region_ratio(edges, height // 4, height * 3 // 4, width // 4, width * 3 // 4))

    luma = np.concatenate(luma_chunks)
    residual_all = np.concatenate(residual_chunks)
    saturation = np.concatenate(saturation_chunks)
    diffs = [float(np.mean(cv2.absdiff(a, b))) for a, b in zip(grays, grays[1:])]
    diff_values = np.asarray(diffs if diffs else [0.0], dtype=np.float64)
    stats = FinishingStats(
        source=str(source.resolve()),
        width=int(info.video_width),
        height=int(info.video_height),
        duration=_r(info.duration),
        fps=_r(info.video_frame_rate),
        samples=len(frames),
        luma_mean=_r(np.mean(luma)),
        luma_median=_r(np.median(luma)),
        luma_std=_r(np.std(luma)),
        luma_p05=_r(np.percentile(luma, 5)),
        luma_p95=_r(np.percentile(luma, 95)),
        shadow_fraction=_r(np.mean(luma <= 8.0)),
        highlight_fraction=_r(np.mean(luma >= 245.0)),
        clipped_highlight_fraction=_r(np.mean(luma >= 252.0)),
        black_frame_fraction=_r(np.mean(frame_black)),
        saturation_mean=_r(np.mean(saturation)),
        saturation_p95=_r(np.percentile(saturation, 95)),
        edge_mean=_r(np.mean(edge_ratios)),
        edge_p95=_r(np.percentile(edge_ratios, 95)),
        residual_mean=_r(np.mean(residual_ratios)),
        residual_p95=_r(np.percentile(residual_ratios, 95)),
        corner_activity=_r(np.mean(corner_values)),
        bottom_activity=_r(np.mean(bottom_values)),
        center_activity=_r(np.mean(center_values)),
        frame_luma_variability=_r(np.std(frame_luma)),
        frame_saturation_variability=_r(np.std(frame_saturation)),
        diff_mean=_r(np.mean(diff_values)),
        diff_p95=_r(np.percentile(diff_values, 95)),
    )
    issues = validate_finishing_stats(stats)
    if issues:
        raise AnalysisError("invalid finishing stats: " + "; ".join(issues))
    del residual_all
    return stats


@dataclass(frozen=True)
class FinishingContext:
    """Prior decisions that constrain how much finishing is safe."""

    grading_enabled: bool = False
    grading_intensity: float = 0.0
    motion_intensity: float = 0.0
    transition_intensity: float = 0.0
    effects_intensity: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "FinishingContext":
        data = _mapping(value, "finishing_context")
        names = tuple(cls.__dataclass_fields__)
        _keys(data, set(names), "finishing_context", names)
        return cls(
            grading_enabled=_bool(data["grading_enabled"], "finishing_context.grading_enabled"),
            grading_intensity=_finite(data["grading_intensity"], "finishing_context.grading_intensity"),
            motion_intensity=_finite(data["motion_intensity"], "finishing_context.motion_intensity"),
            transition_intensity=_finite(data["transition_intensity"], "finishing_context.transition_intensity"),
            effects_intensity=_finite(data["effects_intensity"], "finishing_context.effects_intensity"),
        )


def context_from_plan(plan: engine.EditPlan) -> FinishingContext:
    """Read prior Phase 2-5 choices without changing them."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    grading_enabled = False
    grading_intensity = 0.0
    motion_intensity = 0.0
    transition_intensity = 0.0
    effects_intensity = 0.0
    try:
        grade = cinematic_grade.decision_from_plan(plan)
        if grade is not None and grade.enabled and not grade.rejected:
            grading_enabled = True
            grading_intensity = max(
                abs(grade.contrast - 1.0), abs(grade.saturation - 1.0),
                abs(grade.exposure), abs(grade.highlights),
            )
        motion = dynamic_motion.decision_from_plan(plan)
        if motion is not None and motion.enabled and not motion.rejected:
            motion_intensity = motion.intensity
        transition = cinematic_transition.decision_from_plan(plan)
        if transition is not None and transition.enabled and not transition.rejected:
            transition_intensity = transition.intensity
        fx = action_effects.decision_from_plan(plan)
        if fx is not None and fx.enabled and not fx.rejected:
            effects_intensity = max(item.intensity for item in fx.effects) if fx.effects else 0.0
    except (cinematic_grade.DecisionError, dynamic_motion.DecisionError,
            cinematic_transition.DecisionError, action_effects.DecisionError) as exc:
        raise DecisionError(f"prior decision metadata is invalid: {exc}") from exc
    context = FinishingContext(
        grading_enabled=grading_enabled,
        grading_intensity=_r(_clamp(grading_intensity, 0.0, 1.0)),
        motion_intensity=_r(_clamp(motion_intensity, 0.0, 1.0)),
        transition_intensity=_r(_clamp(transition_intensity, 0.0, 1.0)),
        effects_intensity=_r(_clamp(effects_intensity, 0.0, 1.0)),
    )
    return context


@dataclass(frozen=True)
class FinishingAdjustment:
    """One validated, bounded finishing adjustment."""

    id: str
    kind: str
    intensity: float
    parameters: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "FinishingAdjustment":
        data = _mapping(value, "finishing_adjustment")
        _keys(data, set(cls.__dataclass_fields__), "finishing_adjustment", tuple(cls.__dataclass_fields__))
        adjustment = cls(
            id=_text(data["id"], "finishing_adjustment.id", 80),
            kind=_text(data["kind"], "finishing_adjustment.kind", 40),
            intensity=_finite(data["intensity"], "finishing_adjustment.intensity"),
            parameters=dict(_mapping(data["parameters"], "finishing_adjustment.parameters")),
        )
        issues = validate_finishing_adjustment(adjustment)
        if issues:
            raise DecisionError("invalid finishing adjustment: " + "; ".join(issues))
        return adjustment


def validate_finishing_adjustment(adjustment: FinishingAdjustment) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(adjustment.id):
        issues.append("invalid finishing adjustment id")
    if adjustment.kind not in KINDS:
        issues.append("unsupported finishing adjustment kind")
    if adjustment.kind == "none":
        issues.append("none adjustments should not be stored")
    if not 0.0 < adjustment.intensity <= 1.0:
        issues.append("finishing intensity is outside its safe range")
    try:
        _json_safe(adjustment.parameters, "finishing_adjustment.parameters")
    except DecisionError as exc:
        issues.append(str(exc))
        return tuple(issues)
    forbidden = sorted(set(adjustment.parameters) & _FORBIDDEN_PARAMETERS)
    if forbidden:
        issues.append("unsupported finishing parameters: " + ", ".join(forbidden))
    allowed = ADJUSTMENT_KEYS.get(adjustment.kind, frozenset())
    extra = sorted(set(adjustment.parameters) - allowed)
    if extra:
        issues.append("unexpected finishing parameters: " + ", ".join(extra))
    params = adjustment.parameters
    if adjustment.kind == "sharpen":
        try:
            amount = _finite(params.get("amount"), "sharpen.amount")
            radius = _integer(params.get("radius"), "sharpen.radius", 1, 2)
            threshold = _finite(params.get("threshold"), "sharpen.threshold")
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            if not 0.02 <= amount <= MAX_SHARPEN_AMOUNT:
                issues.append("sharpen amount is outside its safe range")
            if not 2.0 <= threshold <= 12.0:
                issues.append("sharpen threshold is outside its safe range")
            if radius not in (1, 2):
                issues.append("sharpen radius is outside its safe range")
    elif adjustment.kind == "vignette":
        try:
            angle = _finite(params.get("angle"), "vignette.angle")
            strength = _finite(params.get("strength"), "vignette.strength")
            center_x = _finite(params.get("x"), "vignette.x")
            center_y = _finite(params.get("y"), "vignette.y")
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            if not 0.10 <= angle <= math.pi / 8.0 + 1e-6:
                issues.append("vignette angle is outside its safe range")
            if not 0.0 < strength <= MAX_VIGNETTE_STRENGTH + 1e-6:
                issues.append("vignette strength is outside its safe range")
            if abs(center_x - 0.5) > 1e-6 or abs(center_y - 0.5) > 1e-6:
                issues.append("vignette must stay centred")
    elif adjustment.kind == "bloom":
        try:
            strength = _finite(params.get("strength"), "bloom.strength")
            threshold = _finite(params.get("threshold"), "bloom.threshold")
            sigma = _finite(params.get("sigma"), "bloom.sigma")
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            if not 0.0 < strength <= MAX_BLOOM_STRENGTH + 1e-6:
                issues.append("bloom strength is outside its safe range")
            if not 0.70 <= threshold <= 0.95:
                issues.append("bloom threshold is outside its safe range")
            if not 1.0 <= sigma <= 6.0:
                issues.append("bloom radius is outside its safe range")
    elif adjustment.kind == "grain":
        try:
            strength = _finite(params.get("strength"), "grain.strength")
            seed = _integer(params.get("seed"), "grain.seed", 0, 2**31 - 1)
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            if not 0.0 < strength <= MAX_GRAIN_STRENGTH + 1e-6:
                issues.append("grain strength is outside its safe range")
    return tuple(issues)


@dataclass(frozen=True)
class FinishingDecision:
    """A clip-level, inspectable finishing decision."""

    id: str
    profile: str
    enabled: bool
    rejected: bool
    source_duration: float
    timeline_duration: float
    fps: float
    width: int
    height: int
    adjustments: tuple[FinishingAdjustment, ...]
    reasons: tuple[str, ...]
    analysis: dict[str, Any]
    evidence: dict[str, Any]
    provenance: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["adjustments"] = [item.to_dict() for item in self.adjustments]
        data["reasons"] = list(self.reasons)
        data["finishing_version"] = FINISH_VERSION
        return data

    def core_finishing(self) -> engine.FinishingDecision:
        values = {"sharpen": 0.0, "vignette": 0.0, "bloom": 0.0, "grain": 0.0}
        for adjustment in self.adjustments:
            if adjustment.kind in values:
                values[adjustment.kind] = _r(adjustment.intensity)
        return engine.FinishingDecision(
            enabled=self.enabled,
            sharpen=values["sharpen"],
            vignette=values["vignette"],
            halation=values["bloom"],
            grain=values["grain"],
            letterbox=False,
        )

    @classmethod
    def from_mapping(cls, value: Any) -> "FinishingDecision":
        data = _mapping(value, "finishing_decision")
        allowed = set(cls.__dataclass_fields__) | {"finishing_version"}
        _keys(data, allowed, "finishing_decision", tuple(cls.__dataclass_fields__))
        version = _integer(data.get("finishing_version", FINISH_VERSION), "finishing_decision.finishing_version", 1, FINISH_VERSION)
        if version != FINISH_VERSION:
            raise DecisionError(f"unsupported finishing decision version: {version}")
        reasons = data["reasons"]
        if not isinstance(reasons, (list, tuple)):
            raise DecisionError("finishing_decision.reasons must be a list")
        for key in ("analysis", "evidence", "provenance"):
            if not isinstance(data[key], Mapping):
                raise DecisionError(f"finishing_decision.{key} must be an object")
        decision = cls(
            id=_text(data["id"], "finishing_decision.id", 80),
            profile=_text(data["profile"], "finishing_decision.profile", 40),
            enabled=_bool(data["enabled"], "finishing_decision.enabled"),
            rejected=_bool(data["rejected"], "finishing_decision.rejected"),
            source_duration=_finite(data["source_duration"], "finishing_decision.source_duration"),
            timeline_duration=_finite(data["timeline_duration"], "finishing_decision.timeline_duration"),
            fps=_finite(data["fps"], "finishing_decision.fps"),
            width=_integer(data["width"], "finishing_decision.width", 0),
            height=_integer(data["height"], "finishing_decision.height", 0),
            adjustments=tuple(
                FinishingAdjustment.from_mapping(item)
                for item in data["adjustments"]
            ),
            reasons=tuple(
                _text(item, "finishing_decision.reason", 300) for item in reasons
            ),
            analysis=dict(data["analysis"]),
            evidence=dict(data["evidence"]),
            provenance=dict(data["provenance"]),
        )
        issues = validate_finishing_decision(decision)
        if issues:
            raise DecisionError("invalid finishing decision: " + "; ".join(issues))
        return decision


def validate_finishing_decision(decision: FinishingDecision) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(decision.id):
        issues.append("invalid finishing decision id")
    if decision.profile not in PROFILES:
        issues.append("unsupported finishing profile")
    if decision.rejected and decision.enabled:
        issues.append("a rejected decision cannot remain enabled")
    if decision.fps <= 0 or decision.source_duration <= 0 or decision.timeline_duration <= 0:
        issues.append("fps, source duration and timeline duration must be positive")
    if decision.width <= 0 or decision.height <= 0:
        issues.append("dimensions must be positive")
    elif decision.enabled and (decision.width % 2 or decision.height % 2):
        issues.append("enabled finishing requires even dimensions")
    kinds: list[str] = []
    for adjustment in decision.adjustments:
        issues.extend(validate_finishing_adjustment(adjustment))
        kinds.append(adjustment.kind)
    if len(kinds) != len(set(kinds)):
        issues.append("duplicate finishing adjustments are not allowed")
    if decision.enabled and not decision.adjustments:
        issues.append("an enabled finishing decision must contain an adjustment")
    if not decision.enabled and decision.adjustments:
        issues.append("a disabled finishing decision cannot contain adjustments")
    if decision.profile == "none" and decision.enabled:
        issues.append("the none profile cannot enable finishing")
    if decision.profile == "action" and any(kind != "sharpen" for kind in kinds):
        issues.append("action finishing only permits restrained sharpening")
    if decision.profile == "clean" and any(kind != "sharpen" for kind in kinds):
        issues.append("clean finishing only permits restrained sharpening")
    for name in ("analysis", "evidence", "provenance"):
        try:
            _json_safe(getattr(decision, name), f"finishing_decision.{name}")
        except DecisionError as exc:
            issues.append(str(exc))
    if set(decision.provenance) - {"measured", "inferred", "uncertain"}:
        issues.append("finishing provenance has unsupported sections")
    try:
        core = decision.core_finishing()
    except (DecisionError, TypeError, ValueError) as exc:
        issues.append(str(exc))
    else:
        if core.letterbox:
            issues.append("letterboxing is never allowed in phase 6")
    return tuple(issues)


def _provenance(stats: FinishingStats, context: FinishingContext) -> dict[str, Any]:
    return {
        "measured": [
            f"{stats.samples} bounded frames sampled at up to {ANALYSIS_SIDE}px",
            f"edge_mean={stats.edge_mean}",
            f"residual_mean={stats.residual_mean}",
            f"highlight_fraction={stats.highlight_fraction}",
            f"corner_activity={stats.corner_activity}",
            f"bottom_activity={stats.bottom_activity}",
        ],
        "inferred": [
            "softness can justify restrained sharpening only when measured residual is low",
            "prior decisions constrain finishing intensity",
        ],
        "uncertain": [
            "sampled measurements are not a human visual inspection",
            "noise residual is a proxy, not proof of a specific compression defect",
            f"prior context: {context.to_dict()}",
        ],
    }


def _no_finishing(
    stats: FinishingStats,
    profile: str,
    reasons: tuple[str, ...],
    context: FinishingContext | None = None,
    rejected: bool = False,
) -> FinishingDecision:
    context = context or FinishingContext()
    return FinishingDecision(
        id="finishing-1", profile=profile, enabled=False, rejected=rejected,
        source_duration=stats.duration, timeline_duration=stats.duration,
        fps=stats.fps, width=stats.width, height=stats.height,
        adjustments=(), reasons=reasons,
        analysis={"decision": "none", **stats.to_dict()},
        evidence={"stats": stats.to_dict(), "context": context.to_dict()},
        provenance=_provenance(stats, context),
    )


def decide_finishing(
    stats: FinishingStats | Mapping[str, Any],
    profile: str = "clean",
    context: FinishingContext | Mapping[str, Any] | None = None,
) -> FinishingDecision:
    """Choose restrained finishing adjustments from evidence, or explicitly choose none."""
    if not isinstance(stats, FinishingStats):
        stats = FinishingStats.from_mapping(stats)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported finishing profile: {profile}")
    if context is None:
        context = FinishingContext()
    elif isinstance(context, Mapping):
        context = FinishingContext.from_mapping(context)
    if profile == "none":
        return _no_finishing(stats, profile, ("finishing disabled by profile",), context)

    issues = validate_finishing_stats(stats)
    if issues:
        return _no_finishing(stats, profile, ("invalid sampled evidence",), context, True)
    min_side = min(stats.width, stats.height)
    if stats.samples < 4 or stats.duration < MIN_SAFE_CLIP_SECONDS or min_side < MIN_SAFE_SIDE:
        return _no_finishing(stats, profile, ("clip is too short or too small for safe finishing",), context, True)
    if stats.frame_luma_variability > 38.0 or stats.frame_saturation_variability > 55.0:
        return _no_finishing(stats, profile, ("unstable sampled frames",), context, True)
    if stats.clipped_highlight_fraction > 0.25:
        return _no_finishing(stats, profile, ("severe highlight clipping",), context, True)
    if stats.black_frame_fraction > 0.25:
        return _no_finishing(stats, profile, ("sampled frames are mostly black",), context, True)

    strength = {"clean": 0.55, "cinematic": 1.0, "action": 0.65}[profile]
    prior_pressure = max(
        context.grading_intensity, context.motion_intensity,
        context.transition_intensity, context.effects_intensity,
    )
    if prior_pressure >= 0.50:
        return _no_finishing(
            stats, profile,
            ("prior decisions already carry strong visual change",), context,
        )
    if prior_pressure > 0.35:
        strength *= 0.55
    reasons: list[str] = []
    adjustments: list[FinishingAdjustment] = []

    low_noise = stats.residual_mean < 1.20
    has_detail = stats.edge_mean > 0.004 and stats.edge_p95 > 0.010
    soft = stats.edge_mean < 0.120
    safe_edges = stats.corner_activity < 0.045 and stats.bottom_activity < 0.055
    if has_detail and low_noise and soft and safe_edges:
        softness = _clamp((0.120 - stats.edge_mean) / 0.120, 0.0, 1.0)
        base_amount = _clamp(0.055 + 0.095 * softness - stats.residual_mean * 0.015, 0.035, 0.14)
        amount = _r(_clamp(base_amount * strength, 0.0, MAX_SHARPEN_AMOUNT))
        if amount >= 0.02:
            adjustments.append(FinishingAdjustment(
                id="finishing-1-sharpen", kind="sharpen", intensity=_r(amount / MAX_SHARPEN_AMOUNT),
                parameters={"radius": 1 if min_side < 240 else 2, "amount": amount, "threshold": 8.0},
            ))
            reasons.append("measurably soft with low residual: restrained luma sharpening")

    if profile == "cinematic":
        if (
            prior_pressure < 0.30 and min_side >= 200 and safe_edges
            and 60.0 <= stats.luma_median <= 190.0
            and stats.clipped_highlight_fraction < 0.04
            and stats.highlight_fraction < 0.12
        ):
            vignette_strength = _r(_clamp(
                (0.035 + 0.055 * (1.0 - stats.luma_median / 255.0)) * strength,
                0.02, MAX_VIGNETTE_STRENGTH,
            ))
            angle = _r(_clamp(math.pi / 16.0 + vignette_strength * 2.0, math.pi / 16.0, math.pi / 8.0))
            adjustments.append(FinishingAdjustment(
                id="finishing-1-vignette", kind="vignette",
                intensity=_r(vignette_strength / MAX_VIGNETTE_STRENGTH),
                parameters={"angle": angle, "strength": vignette_strength, "x": 0.5, "y": 0.5},
            ))
            reasons.append("quiet corners and bottom: very subtle centred vignette")

        if (
            prior_pressure < 0.25 and 0.004 <= stats.highlight_fraction <= 0.08
            and stats.clipped_highlight_fraction < 0.02
            and stats.luma_p95 >= 205.0 and stats.luma_p95 <= 249.0
            and stats.center_activity < 0.075 and stats.saturation_p95 < 235.0
        ):
            bloom_strength = _r(_clamp((0.035 + stats.highlight_fraction * 0.35) * strength, 0.02, MAX_BLOOM_STRENGTH))
            adjustments.append(FinishingAdjustment(
                id="finishing-1-bloom", kind="bloom",
                intensity=_r(bloom_strength / MAX_BLOOM_STRENGTH),
                parameters={"strength": bloom_strength, "threshold": 0.82, "sigma": 3.0},
            ))
            reasons.append("unclipped highlights: bounded highlight bloom")

        # Deterministic grain remains an explicit, bounded adjustment only. Sampled evidence
        # cannot justify adding noise as a quality improvement, so no preset selects it.

    if not adjustments:
        return _no_finishing(
            stats, profile,
            ("evidence does not justify a safe finishing adjustment",), context,
        )

    decision = FinishingDecision(
        id="finishing-1", profile=profile, enabled=True, rejected=False,
        source_duration=stats.duration, timeline_duration=stats.duration,
        fps=stats.fps, width=stats.width, height=stats.height,
        adjustments=tuple(adjustments), reasons=tuple(reasons),
        analysis=stats.to_dict(),
        evidence={"stats": stats.to_dict(), "context": context.to_dict()},
        provenance=_provenance(stats, context),
    )
    issues = validate_finishing_decision(decision)
    if issues:
        return _no_finishing(
            stats, profile, ("adaptive values exceeded safety limits",), context, True,
        )
    return decision


def decide_for_plan(
    plan: engine.EditPlan,
    profile: str = "clean",
    stats: FinishingStats | Mapping[str, Any] | None = None,
    samples: int = 10,
    timeout: float = 20.0,
) -> FinishingDecision:
    """Analyse an explicit plan and decide whether finishing is justified."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported finishing profile: {profile}")
    try:
        source = storage.validate_within_project(Path(plan.source.path), "finishing source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise DecisionError(str(exc)) from exc
    if not source.is_file():
        raise DecisionError(f"finishing source is missing: {source}")
    measured = stats if isinstance(stats, FinishingStats) else (
        FinishingStats.from_mapping(stats) if stats is not None else analyze_clip(source, samples=samples, timeout=timeout)
    )
    try:
        evidence_source = Path(measured.source).resolve()
    except (TypeError, ValueError, OSError) as exc:
        raise DecisionError("finishing evidence has an invalid source") from exc
    if evidence_source != source.resolve():
        raise DecisionError("finishing evidence belongs to a different source")
    if (measured.width, measured.height) != (plan.render.width, plan.render.height):
        raise DecisionError("finishing evidence dimensions do not match the plan render settings")
    if abs(measured.fps - plan.render.fps) > 0.25:
        raise DecisionError("finishing evidence frame rate does not match the plan")
    context = context_from_plan(plan)
    timeline_duration = float(sum(
        segment.end - segment.start for segment in plan.timeline if segment.enabled
    ))
    decision = decide_finishing(measured, profile, context)
    return replace(decision, timeline_duration=_r(timeline_duration))


def apply_to_plan(plan: engine.EditPlan, decision: FinishingDecision) -> engine.EditPlan:
    """Attach a validated finishing decision to a copy of the Phase 1 plan."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    issues = validate_finishing_decision(decision)
    if issues:
        raise DecisionError("invalid finishing decision: " + "; ".join(issues))
    metadata = dict(plan.metadata)
    metadata[FINISH_KEY] = decision.to_dict()
    updated = replace(
        plan,
        decisions=replace(plan.decisions, finishing=decision.core_finishing()),
        metadata=metadata,
    )
    engine.require_valid_plan(updated)
    return updated


def decision_from_plan(plan: engine.EditPlan) -> FinishingDecision | None:
    """Read and strictly cross-check Phase 6 metadata against core plan fields."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    raw = plan.metadata.get(FINISH_KEY)
    if raw is None:
        return None
    decision = FinishingDecision.from_mapping(raw)
    if decision.core_finishing() != plan.decisions.finishing:
        raise DecisionError("finishing metadata does not match plan finishing fields")
    return decision


def _adjustment_chain(adjustment: FinishingAdjustment) -> str:
    """Return one bounded single-stream chain; bloom needs a split graph."""
    params = adjustment.parameters
    if adjustment.kind == "sharpen":
        size = 3 if int(params["radius"]) == 1 else 5
        return f"unsharp={size}:{size}:{_num(params['amount'])}:{size}:{size}:0.0"
    if adjustment.kind == "vignette":
        return f"vignette={_num(params['angle'])}:x0=w/2:y0=h/2"
    if adjustment.kind == "grain":
        strength = int(round(float(params["strength"]) * 100.0))
        return f"noise=alls={strength}:allf=t+u:all_seed={int(params['seed'])}"
    raise DecisionError(f"unsupported single-stream finishing adjustment: {adjustment.kind}")


def finishing_filter(decision: FinishingDecision) -> str:
    """Return single-stream finishing filters; bloom is built in _build_graph()."""
    issues = validate_finishing_decision(decision)
    if issues:
        raise DecisionError("invalid finishing decision: " + "; ".join(issues))
    if not decision.enabled:
        return ""
    return ",".join(
        _adjustment_chain(item) for item in decision.adjustments if item.kind != "bloom"
    )


def _num_filter(decision: FinishingDecision) -> str:
    """Return a compact label used for graph construction."""
    return ",".join(item.kind for item in decision.adjustments) or "none"


def _build_graph(
    plan: engine.EditPlan,
    decision: FinishingDecision,
    include_grading: bool,
    include_motion: bool,
) -> tuple[str, str]:
    """Build a bounded full-clip filter graph and return (graph, video_label)."""
    parts = ["[0:v]null[vbase]"]
    label = "[vbase]"
    for index, adjustment in enumerate(decision.adjustments, start=1):
        next_label = f"[vfin{index}]"
        if adjustment.kind in ("sharpen", "vignette", "grain"):
            parts.append(f"{label}{_adjustment_chain(adjustment)}{next_label}")
        elif adjustment.kind == "bloom":
            params = adjustment.parameters
            cutoff = int(round(255.0 * float(params["threshold"])))
            parts.extend((
                f"{label}split=2[vbloombase{index}][vbloomsrc{index}]",
                f"[vbloomsrc{index}]lutrgb=r='if(gte(val,{cutoff}),val,0)':"
                f"g='if(gte(val,{cutoff}),val,0)':"
                f"b='if(gte(val,{cutoff}),val,0)',"
                f"gblur=sigma={_num(params['sigma'])}[vbloomglow{index}]",
                f"[vbloombase{index}][vbloomglow{index}]blend=all_mode=screen:"
                f"all_opacity={_num(params['strength'])}{next_label}",
            ))
        else:
            raise DecisionError(f"unsupported finishing adjustment: {adjustment.kind}")
        label = next_label

    tail: list[str] = []
    if include_motion:
        try:
            motion_decision = dynamic_motion.decision_from_plan(plan)
        except dynamic_motion.DecisionError as exc:
            raise RenderError(f"invalid motion metadata on plan: {exc}") from exc
        if motion_decision is not None and motion_decision.enabled and not motion_decision.rejected:
            motion_chain = dynamic_motion.motion_filter(motion_decision)
            if motion_chain:
                tail.append(motion_chain)
    if include_grading:
        try:
            grade_decision = cinematic_grade.decision_from_plan(plan)
        except cinematic_grade.DecisionError as exc:
            raise RenderError(f"invalid grading metadata on plan: {exc}") from exc
        if grade_decision is not None and grade_decision.enabled and not grade_decision.rejected:
            grade_chain = cinematic_grade.grading_filter(grade_decision)
            if grade_chain:
                tail.append(grade_chain)
    if tail:
        parts.append(f"{label}{','.join(tail)}[vout]")
        label = "[vout]"
    return ";".join(parts), label


def _border_black_fraction(video: Path, samples: int = 6, timeout: float = 20.0) -> float:
    info = media_probe.probe_media(video, timeout=timeout)
    capture = cv2.VideoCapture(str(video))
    if not capture.isOpened():
        return 1.0
    values: list[float] = []
    try:
        margin = min(0.15, info.duration * 0.05)
        usable = info.duration - 2.0 * margin
        for index in range(samples):
            stamp = margin + usable * index / max(samples - 1, 1)
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            band = max(1, min(gray.shape) // 50)
            border = np.concatenate((
                gray[:band, :].ravel(), gray[-band:, :].ravel(),
                gray[:, :band].ravel(), gray[:, -band:].ravel(),
            ))
            values.append(float(np.mean(border <= 3)))
    finally:
        capture.release()
    return _r(float(np.mean(values))) if values else 1.0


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
    if abs(output.duration - source.duration) > max(0.15, source.duration * 0.03):
        issues.append("output duration changed")
    if output.has_audio != source.has_audio:
        issues.append("audio presence changed")
    return issues


def render_finishing(
    plan: engine.EditPlan,
    decision: FinishingDecision | None = None,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
    include_grading: bool = True,
    include_motion: bool = True,
) -> dict[str, Any]:
    """Render explicit validated finishing to a separate B: output, then validate it."""
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise RenderError("no finishing decision is attached to the plan")
    issues = validate_finishing_decision(resolved)
    if issues:
        raise RenderError("invalid finishing decision: " + "; ".join(issues))
    if resolved.rejected:
        raise RenderError("finishing decision was rejected; nothing was rendered")
    engine.require_valid_plan(plan, verify_source=True)
    intent = engine.prepare_render(plan, name=output_name, data_root=data_root, allow_overwrite=allow_overwrite)
    source_path = Path(intent.source_path)
    final_path = Path(intent.output_path)
    source_info = media_probe.probe_media(source_path, timeout=timeout)
    if not source_info.has_video or source_info.video_width <= 0 or source_info.video_height <= 0:
        raise RenderError("source video stream is unusable")
    if (source_info.video_width, source_info.video_height) != (plan.render.width, plan.render.height):
        raise RenderError("finishing render requires plan dimensions to match the source")
    if (source_info.video_width, source_info.video_height) != (resolved.width, resolved.height):
        raise RenderError("finishing decision dimensions do not match the source")
    if abs(source_info.duration - resolved.source_duration) > 0.2:
        raise RenderError("finishing decision duration does not match the source")

    graph, video_label = _build_graph(
        plan, resolved, include_grading, include_motion
    )
    temporary = engine.resolve_output_path(
        source_path,
        f".{final_path.stem}.{uuid.uuid4().hex}.partial.mp4",
        data_root=data_root,
        create_parent=True,
    )
    started = time.perf_counter()
    last_error = "no encoder attempt completed"
    published = False
    encoder_used = "unknown"
    audio_mode = "none"
    grading_applied = False
    motion_applied = False
    if include_grading:
        try:
            grade = cinematic_grade.decision_from_plan(plan)
        except cinematic_grade.DecisionError as exc:
            raise RenderError(f"invalid grading metadata on plan: {exc}") from exc
        grading_applied = bool(grade is not None and grade.enabled and not grade.rejected
                               and cinematic_grade.grading_filter(grade))
    if include_motion:
        try:
            motion = dynamic_motion.decision_from_plan(plan)
        except dynamic_motion.DecisionError as exc:
            raise RenderError(f"invalid motion metadata on plan: {exc}") from exc
        motion_applied = bool(motion is not None and motion.enabled and not motion.rejected
                              and dynamic_motion.motion_filter(motion))
    try:
        for encoder_args in encoders.h264(cq=plan.render.crf, x264_preset=plan.render.preset):
            audio_modes = [["-c:a", "copy"], ["-c:a", "aac", "-b:a", "128k"]] if source_info.has_audio else [[]]
            for audio_args in audio_modes:
                command = [
                    "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                    "-i", str(source_path), "-filter_complex", graph, "-map", video_label,
                ]
                if source_info.has_audio:
                    command += ["-map", "0:a:0"]
                command += [
                    *audio_args,
                    *encoder_args,
                    "-pix_fmt", plan.render.pixel_format,
                    "-threads", str(max(1, min(4, int(plan.processing.threads or 2)))),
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
        grain_strength = max((
            float(item.parameters["strength"])
            for item in resolved.adjustments if item.kind == "grain"
        ), default=0.0)
        sharpen_amount = max((
            float(item.parameters["amount"])
            for item in resolved.adjustments if item.kind == "sharpen"
        ), default=0.0)
        residual_allowance = (
            0.025 + 1.25 * sharpen_amount
            + (0.6 * grain_strength * 255.0 if grain_strength else 0.0)
        )
        if after.black_frame_fraction > before.black_frame_fraction + 0.10:
            flags.append("unexpected black frames")
        if after_border > before_border + 0.05:
            flags.append("black border increased")
        if before.edge_mean > 0.01 and after.edge_mean > before.edge_mean * 2.2 + 0.01:
            flags.append("excessive sharpening or halos")
        if after.residual_mean > before.residual_mean + residual_allowance:
            flags.append("noise or grain amplified")
        if abs(after.luma_mean - before.luma_mean) > 18.0:
            flags.append("large brightness shift")
        if after.clipped_highlight_fraction > before.clipped_highlight_fraction + 0.03:
            flags.append("highlight clipping increased")
        if after.shadow_fraction > before.shadow_fraction + 0.12:
            flags.append("shadow clipping increased")
        if after.diff_p95 > before.diff_p95 + 25.0:
            flags.append("abrupt visual discontinuity")

        elapsed = time.perf_counter() - started
        temporary.replace(final_path)
        return {
            "source": str(source_path),
            "output": str(final_path),
            "plan_id": plan.id,
            "decision_id": resolved.id,
            "profile": resolved.profile,
            "finishing_applied": bool(resolved.enabled and resolved.adjustments),
            "adjustments": [item.to_dict() for item in resolved.adjustments],
            "filter_complex": graph,
            "finishing_filter": finishing_filter(resolved),
            "finishing_graph": _num_filter(resolved),
            "encoder": encoder_used,
            "audio_mode": audio_mode,
            "grading_applied": grading_applied,
            "motion_applied": motion_applied,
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
            "expected_grain_strength": _r(grain_strength),
            "expected_sharpen_amount": _r(sharpen_amount),
            "residual_allowance": _r(residual_allowance),
            "quality_flags": flags,
            "full_decode_validated": True,
        }
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
