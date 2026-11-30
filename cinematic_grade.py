"""Isolated adaptive cinematic color grading for already-generated clips.

This module extends the Phase 1 post-clip foundation without modifying it. It analyses
sampled frames with the existing OpenCV/NumPy stack, produces restrained grading
decisions inside the validated edit-plan model, and provides a bounded FFmpeg render
boundary that never writes to the source clip.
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

import encoders
import media_probe
import postclip_engine as engine
import storage

GRADING_VERSION = 1
GRADING_KEY = "postclip_grading"
PROFILES = frozenset({"auto", "natural", "vibrant", "cool", "warm", "neutral"})
TONAL_MODES = frozenset({"none", "filmsoft"})
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_MAX_SAMPLES = 16
_ANALYSIS_SIDE = 512

_CORE_PROFILES = {
    "auto": "custom",
    "natural": "custom",
    "vibrant": "custom",
    "cool": "cool",
    "warm": "warm",
    "neutral": "neutral",
}


class GradingError(engine.PostClipError):
    """Base class for explicit grading failures."""


class AnalysisError(GradingError):
    """Raised when representative frames cannot be analysed safely."""


class DecisionError(GradingError, ValueError):
    """Raised for invalid or unsafe grading decisions."""


class RenderError(GradingError):
    """Raised when a grading render cannot be completed and validated."""


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _r(value: float) -> float:
    return round(float(value), 4)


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


@dataclass(frozen=True)
class FrameStats:
    """JSON-safe summary of sampled frames; never stores full frames."""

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
    saturation_mean: float
    saturation_median: float
    saturation_p95: float
    balance_r: float
    balance_g: float
    balance_b: float
    frame_luma_variability: float
    frame_saturation_variability: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "FrameStats":
        data = _mapping(value, "frame_stats")
        _keys(data, set(cls.__dataclass_fields__), "frame_stats", tuple(cls.__dataclass_fields__))
        return cls(
            source=_text(data["source"], "frame_stats.source", 1000),
            width=int(_finite(data["width"], "frame_stats.width")),
            height=int(_finite(data["height"], "frame_stats.height")),
            duration=_finite(data["duration"], "frame_stats.duration"),
            fps=_finite(data["fps"], "frame_stats.fps"),
            samples=int(_finite(data["samples"], "frame_stats.samples")),
            luma_mean=_finite(data["luma_mean"], "frame_stats.luma_mean"),
            luma_median=_finite(data["luma_median"], "frame_stats.luma_median"),
            luma_std=_finite(data["luma_std"], "frame_stats.luma_std"),
            luma_p05=_finite(data["luma_p05"], "frame_stats.luma_p05"),
            luma_p95=_finite(data["luma_p95"], "frame_stats.luma_p95"),
            shadow_fraction=_finite(data["shadow_fraction"], "frame_stats.shadow_fraction"),
            highlight_fraction=_finite(data["highlight_fraction"], "frame_stats.highlight_fraction"),
            saturation_mean=_finite(data["saturation_mean"], "frame_stats.saturation_mean"),
            saturation_median=_finite(data["saturation_median"], "frame_stats.saturation_median"),
            saturation_p95=_finite(data["saturation_p95"], "frame_stats.saturation_p95"),
            balance_r=_finite(data["balance_r"], "frame_stats.balance_r"),
            balance_g=_finite(data["balance_g"], "frame_stats.balance_g"),
            balance_b=_finite(data["balance_b"], "frame_stats.balance_b"),
            frame_luma_variability=_finite(data["frame_luma_variability"], "frame_stats.frame_luma_variability"),
            frame_saturation_variability=_finite(data["frame_saturation_variability"], "frame_stats.frame_saturation_variability"),
        )


def analyze_clip(path: Any, samples: int = 10, timeout: float = 20.0) -> FrameStats:
    """Probe and sample representative frames without loading the whole clip into RAM."""
    try:
        source = storage.validate_within_project(Path(path), "grading source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"grading source is missing: {source}")
    try:
        count = int(samples)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AnalysisError("samples must be a whole number") from exc
    count = max(3, min(_MAX_SAMPLES, count))
    try:
        info = media_probe.probe_media(source, timeout=timeout)
    except media_probe.MediaProbeError as exc:
        raise AnalysisError(str(exc)) from exc
    if not info.has_video or info.video_width <= 0 or info.video_height <= 0 or info.duration <= 0:
        raise AnalysisError("grading source has no usable video stream or duration")

    scale = min(1.0, _ANALYSIS_SIDE / float(max(info.video_width, info.video_height)))
    target_size = (max(2, int(info.video_width * scale)), max(2, int(info.video_height * scale)))
    margin = min(0.15, info.duration * 0.05)
    usable = info.duration - 2 * margin
    timestamps = [margin + usable * index / (count - 1) for index in range(count)]

    capture = cv2.VideoCapture(str(source))
    if not capture.isOpened():
        raise AnalysisError("OpenCV could not open the grading source")
    frames: list[np.ndarray] = []
    try:
        for stamp in timestamps:
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if ok and frame is not None and getattr(frame, "size", 0):
                frames.append(cv2.resize(frame, target_size, interpolation=cv2.INTER_AREA))
        if len(frames) < 3:
            capture.set(cv2.CAP_PROP_POS_MSEC, 0.0)
            step_seconds = max(0.05, info.duration / count)
            next_stamp = 0.0
            index = 0
            while len(frames) < count and index < 2000:
                ok, frame = capture.read()
                if not ok or frame is None:
                    break
                if float(index) / max(info.video_frame_rate or 30.0, 1.0) >= next_stamp:
                    frames.append(cv2.resize(frame, target_size, interpolation=cv2.INTER_AREA))
                    next_stamp += step_seconds
                index += 1
    finally:
        capture.release()
    if len(frames) < 3:
        raise AnalysisError("could not sample at least three usable frames")

    luma_chunks: list[np.ndarray] = []
    sat_chunks: list[np.ndarray] = []
    frame_luma: list[float] = []
    frame_saturation: list[float] = []
    channel_sums = np.zeros(3, dtype=np.float64)
    pixel_count = 0
    for frame in frames:
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32)
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        saturation = hsv[:, :, 1].astype(np.float32)
        luma_chunks.append(gray.ravel())
        sat_chunks.append(saturation.ravel())
        frame_luma.append(float(np.mean(gray)))
        frame_saturation.append(float(np.mean(saturation)))
        bgr_mean = np.mean(frame.astype(np.float32), axis=(0, 1))
        channel_sums += np.asarray([bgr_mean[2], bgr_mean[1], bgr_mean[0]], dtype=np.float64)
        pixel_count += int(gray.size)

    luma = np.concatenate(luma_chunks)
    saturation = np.concatenate(sat_chunks)
    balance = channel_sums / float(len(frames))
    return FrameStats(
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
        shadow_fraction=_r(np.mean(luma <= 5.0)),
        highlight_fraction=_r(np.mean(luma >= 250.0)),
        saturation_mean=_r(np.mean(saturation)),
        saturation_median=_r(np.median(saturation)),
        saturation_p95=_r(np.percentile(saturation, 95)),
        balance_r=_r(balance[0]),
        balance_g=_r(balance[1]),
        balance_b=_r(balance[2]),
        frame_luma_variability=_r(np.std(frame_luma)),
        frame_saturation_variability=_r(np.std(frame_saturation)),
    )


@dataclass(frozen=True)
class GradingDecision:
    """Restrained, fully validated grading values for one clip."""

    profile: str
    enabled: bool
    exposure: float
    contrast: float
    saturation: float
    temperature: float
    highlights: float
    shadows: float
    vibrancy: float
    tint: float
    balance_r: float
    balance_g: float
    balance_b: float
    tonal: str
    rejected: bool
    reasons: tuple[str, ...] = ()
    analysis: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        data["grading_version"] = GRADING_VERSION
        return data

    def core_grade(self) -> engine.ColorGrade:
        notes = "; ".join(self.reasons)[:480]
        return engine.ColorGrade(
            enabled=self.enabled,
            profile=_CORE_PROFILES[self.profile],
            exposure=self.exposure,
            contrast=self.contrast,
            saturation=self.saturation,
            temperature=self.temperature,
            highlights=self.highlights,
            shadows=self.shadows,
            notes=notes,
        )

    def to_metadata(self) -> dict[str, Any]:
        return self.to_dict()

    @classmethod
    def from_mapping(cls, value: Any) -> "GradingDecision":
        data = _mapping(value, "grading_decision")
        allowed = set(cls.__dataclass_fields__) | {"grading_version"}
        _keys(data, allowed, "grading_decision", tuple(cls.__dataclass_fields__))
        version = int(_finite(data.get("grading_version", GRADING_VERSION), "grading_decision.grading_version"))
        if version != GRADING_VERSION:
            raise DecisionError(f"unsupported grading decision version: {version}")
        reasons = data["reasons"]
        if not isinstance(reasons, (list, tuple)):
            raise DecisionError("grading_decision.reasons must be a list")
        analysis = data.get("analysis", {})
        if not isinstance(analysis, Mapping):
            raise DecisionError("grading_decision.analysis must be an object")
        decision = cls(
            profile=_text(data["profile"], "grading_decision.profile", 40),
            enabled=data["enabled"] if isinstance(data["enabled"], bool) else _fail("grading_decision.enabled must be true or false"),
            exposure=_finite(data["exposure"], "grading_decision.exposure"),
            contrast=_finite(data["contrast"], "grading_decision.contrast"),
            saturation=_finite(data["saturation"], "grading_decision.saturation"),
            temperature=_finite(data["temperature"], "grading_decision.temperature"),
            highlights=_finite(data["highlights"], "grading_decision.highlights"),
            shadows=_finite(data["shadows"], "grading_decision.shadows"),
            vibrancy=_finite(data["vibrancy"], "grading_decision.vibrancy"),
            tint=_finite(data["tint"], "grading_decision.tint"),
            balance_r=_finite(data["balance_r"], "grading_decision.balance_r"),
            balance_g=_finite(data["balance_g"], "grading_decision.balance_g"),
            balance_b=_finite(data["balance_b"], "grading_decision.balance_b"),
            tonal=_text(data["tonal"], "grading_decision.tonal", 40),
            rejected=data["rejected"] if isinstance(data["rejected"], bool) else _fail("grading_decision.rejected must be true or false"),
            reasons=tuple(_text(item, "grading_decision.reason", 300) for item in reasons),
            analysis=dict(analysis),
        )
        issues = validate_grading_decision(decision)
        if issues:
            raise DecisionError("invalid grading decision: " + "; ".join(issues))
        return decision


def _fail(message: str) -> Any:
    raise DecisionError(message)


def validate_grading_decision(decision: GradingDecision) -> tuple[str, ...]:
    issues: list[str] = []
    if decision.profile not in PROFILES:
        issues.append("unsupported grading profile")
    if decision.tonal not in TONAL_MODES:
        issues.append("unsupported tonal mode")
    limits = (
        ("exposure", decision.exposure, -0.35, 0.35),
        ("contrast", decision.contrast, 0.90, 1.15),
        ("saturation", decision.saturation, 0.90, 1.12),
        ("temperature", decision.temperature, -0.10, 0.10),
        ("highlights", decision.highlights, -0.25, 0.10),
        ("shadows", decision.shadows, -0.05, 0.20),
        ("vibrancy", decision.vibrancy, 0.95, 1.08),
        ("tint", decision.tint, -0.05, 0.05),
        ("balance_r", decision.balance_r, 0.95, 1.05),
        ("balance_g", decision.balance_g, 0.95, 1.05),
        ("balance_b", decision.balance_b, 0.95, 1.05),
    )
    for name, value, low, high in limits:
        if not low <= value <= high:
            issues.append(f"{name} is outside its safe range")
    if decision.rejected and decision.enabled:
        issues.append("a rejected decision cannot remain enabled")
    return tuple(issues)


def _analysis_summary(stats: FrameStats) -> dict[str, Any]:
    return {
        "samples": stats.samples,
        "luma_median": stats.luma_median,
        "luma_std": stats.luma_std,
        "luma_p05": stats.luma_p05,
        "luma_p95": stats.luma_p95,
        "shadow_fraction": stats.shadow_fraction,
        "highlight_fraction": stats.highlight_fraction,
        "saturation_mean": stats.saturation_mean,
        "balance_r": stats.balance_r,
        "balance_g": stats.balance_g,
        "balance_b": stats.balance_b,
        "frame_luma_variability": stats.frame_luma_variability,
    }


def _neutral_decision(profile: str, stats: FrameStats, reasons: tuple[str, ...]) -> GradingDecision:
    return GradingDecision(
        profile=profile,
        enabled=False,
        exposure=0.0,
        contrast=1.0,
        saturation=1.0,
        temperature=0.0,
        highlights=0.0,
        shadows=0.0,
        vibrancy=1.0,
        tint=0.0,
        balance_r=1.0,
        balance_g=1.0,
        balance_b=1.0,
        tonal="none",
        rejected=True,
        reasons=reasons,
        analysis=_analysis_summary(stats),
    )


def decide_grading(stats: FrameStats | Mapping[str, Any], profile: str = "auto") -> GradingDecision:
    """Derive restrained adaptive values from sampled-frame statistics."""
    if not isinstance(stats, FrameStats):
        stats = FrameStats.from_mapping(stats)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported grading profile: {profile}")
    reasons: list[str] = []
    if stats.samples < 3:
        return _neutral_decision(profile, stats, ("too few sampled frames",))
    if stats.highlight_fraction > 0.18 and stats.shadow_fraction > 0.18:
        return _neutral_decision(profile, stats, ("severe highlight and shadow clipping",))
    if stats.frame_luma_variability > 35.0:
        return _neutral_decision(profile, stats, ("unstable brightness across frames",))
    if stats.frame_saturation_variability > 45.0:
        return _neutral_decision(profile, stats, ("unstable colour across frames",))

    strength = {"auto": 1.0, "natural": 0.75, "vibrant": 0.90, "cool": 0.75, "warm": 0.75, "neutral": 0.25}[profile]
    luma = stats.luma_median
    if luma < 60.0:
        exposure = _clamp(0.03 + (60.0 - luma) / 320.0, 0.0, 0.22)
        reasons.append("dark footage: gentle lift only")
    elif luma > 165.0:
        exposure = -_clamp((luma - 165.0) / 420.0, 0.0, 0.14)
        reasons.append("bright footage: slight highlight restraint")
    else:
        exposure = 0.01 if luma < 115.0 else 0.0

    if stats.luma_std < 28.0:
        contrast = 1.05 + (28.0 - stats.luma_std) / 600.0
        reasons.append("low contrast: mild contrast lift")
    elif stats.luma_std > 70.0:
        contrast = 0.97
        reasons.append("high native contrast: no extra contrast")
    else:
        contrast = 1.02

    if stats.highlight_fraction > 0.05:
        highlights = -_clamp(stats.highlight_fraction * 0.60, 0.0, 0.12)
        reasons.append("clipped highlights: local roll-off")
    elif stats.luma_p95 > 235.0 or luma > 165.0:
        highlights = -0.02
    else:
        highlights = 0.0

    if stats.shadow_fraction > 0.05:
        shadows = _clamp(stats.shadow_fraction * 0.50, 0.0, 0.10)
        reasons.append("crushed shadows: gentle shadow lift")
    else:
        shadows = 0.015

    if stats.saturation_mean < 55.0:
        saturation = _clamp(1.03 + (55.0 - stats.saturation_mean) / 1200.0, 1.0, 1.08)
        reasons.append("low saturation: restrained saturation lift")
    elif stats.saturation_mean > 145.0:
        saturation = 0.96
        reasons.append("high saturation: no extra saturation")
    else:
        saturation = 1.01
    vibrancy = _clamp(1.0 + (saturation - 1.0) * 0.45, 0.98, 1.04)

    channel_delta = stats.balance_r - stats.balance_b
    if channel_delta < -8.0:
        temperature = 0.025
        reasons.append("cool balance: slight warmth")
    elif channel_delta > 8.0:
        temperature = -0.025
        reasons.append("warm balance: slight cooling")
    else:
        temperature = 0.0
    if profile == "warm":
        temperature += 0.015
    elif profile == "cool":
        temperature -= 0.015
    elif profile == "vibrant":
        saturation = _clamp(saturation + 0.01, 0.9, 1.10)
        vibrancy = _clamp(vibrancy + 0.01, 0.95, 1.06)

    green_delta = stats.balance_g - (stats.balance_r + stats.balance_b) / 2.0
    tint = -_clamp(green_delta / 600.0, -0.02, 0.02)

    average = (stats.balance_r + stats.balance_g + stats.balance_b) / 3.0
    denominator = max(average, 1.0)
    balance_r = _clamp(1.0 + (average - stats.balance_r) / denominator * 0.02, 0.97, 1.03)
    balance_g = _clamp(1.0 + (average - stats.balance_g) / denominator * 0.02, 0.97, 1.03)
    balance_b = _clamp(1.0 + (average - stats.balance_b) / denominator * 0.02, 0.97, 1.03)

    neutral = GradingDecision(
        profile=profile, enabled=True, exposure=0.0, contrast=1.0, saturation=1.0,
        temperature=0.0, highlights=0.0, shadows=0.0, vibrancy=1.0, tint=0.0,
        balance_r=1.0, balance_g=1.0, balance_b=1.0, tonal="none", rejected=False,
    )
    adjusted = GradingDecision(
        profile=profile,
        enabled=True,
        exposure=_r(exposure * strength),
        contrast=_r(1.0 + (contrast - 1.0) * strength),
        saturation=_r(1.0 + (saturation - 1.0) * strength),
        temperature=_r(temperature * strength),
        highlights=_r(highlights * strength),
        shadows=_r(shadows * strength),
        vibrancy=_r(1.0 + (vibrancy - 1.0) * strength),
        tint=_r(tint * strength),
        balance_r=_r(1.0 + (balance_r - 1.0) * strength),
        balance_g=_r(1.0 + (balance_g - 1.0) * strength),
        balance_b=_r(1.0 + (balance_b - 1.0) * strength),
        tonal="filmsoft",
        rejected=False,
        reasons=tuple(reasons),
        analysis=_analysis_summary(stats),
    )
    issues = validate_grading_decision(adjusted)
    if issues:
        return replace(neutral, reasons=("adaptive values exceeded safety limits",), analysis=_analysis_summary(stats))
    return adjusted


def apply_to_plan(plan: engine.EditPlan, decision: GradingDecision) -> engine.EditPlan:
    """Attach a validated decision to a copy of the Phase 1 plan."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    issues = validate_grading_decision(decision)
    if issues:
        raise DecisionError("invalid grading decision: " + "; ".join(issues))
    metadata = dict(plan.metadata)
    metadata[GRADING_KEY] = decision.to_metadata()
    updated = replace(plan, decisions=replace(plan.decisions, color_grade=decision.core_grade()), metadata=metadata)
    engine.require_valid_plan(updated)
    return updated


def decision_from_plan(plan: engine.EditPlan) -> GradingDecision | None:
    """Read and cross-check grading metadata against the Phase 1 color-grade fields."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    raw = plan.metadata.get(GRADING_KEY)
    if raw is None:
        return None
    decision = GradingDecision.from_mapping(raw)
    if decision.core_grade() != plan.decisions.color_grade:
        raise DecisionError("grading metadata does not match plan color_grade fields")
    return decision


def grading_filter(decision: GradingDecision) -> str:
    """Build a bounded FFmpeg filter chain; no effect is applied to source files."""
    issues = validate_grading_decision(decision)
    if issues:
        raise DecisionError("invalid grading decision: " + "; ".join(issues))
    if not decision.enabled or decision.rejected:
        return ""
    saturation = _clamp(decision.saturation + (decision.vibrancy - 1.0) * 0.5, 0.90, 1.12)
    brightness = _clamp(decision.exposure * 0.35, -0.08, 0.08)
    gamma = _clamp(1.0 + decision.exposure * 0.60, 0.90, 1.10)
    eq = (
        f"eq=brightness={brightness:.4f}:contrast={decision.contrast:.4f}"
        f":saturation={saturation:.4f}:gamma={gamma:.4f}"
    )
    shadow_point = _clamp(0.25 + decision.shadows * 0.22, 0.20, 0.30)
    highlight_point = _clamp(0.75 + decision.highlights * 0.22, 0.68, 0.78)
    curves = (
        f"curves=master='0/0 0.25/{shadow_point:.4f} 0.5/0.5 "
        f"0.75/{highlight_point:.4f} 1/1'"
    )
    rs = _clamp((decision.balance_r - 1.0) + decision.temperature * 0.5, -0.05, 0.05)
    bs = _clamp((decision.balance_b - 1.0) - decision.temperature * 0.5, -0.05, 0.05)
    gs = _clamp(decision.balance_g - 1.0, -0.05, 0.05)
    rm = _clamp((decision.balance_r - 1.0) + decision.temperature * 0.3, -0.05, 0.05)
    bm = _clamp((decision.balance_b - 1.0) - decision.temperature * 0.3, -0.05, 0.05)
    gm = _clamp((decision.balance_g - 1.0) + decision.tint * 0.25, -0.05, 0.05)
    balance = (
        f"colorbalance=rs={rs:.4f}:gs={gs:.4f}:bs={bs:.4f}"
        f":rm={rm:.4f}:gm={gm:.4f}:bm={bm:.4f}"
    )
    return ",".join((eq, curves, balance))


def _probe_checks(source: media_probe.MediaInfo, output: media_probe.MediaInfo) -> list[str]:
    issues: list[str] = []
    if not output.has_video:
        issues.append("output has no video stream")
        return issues
    if output.video_width != source.video_width or output.video_height != source.video_height:
        issues.append("output resolution changed")
    if source.video_frame_rate > 0 and abs(output.video_frame_rate - source.video_frame_rate) > 0.25:
        issues.append("output frame rate changed")
    tolerance = max(0.15, source.duration * 0.03)
    if abs(output.duration - source.duration) > tolerance:
        issues.append("output duration changed")
    if output.has_audio != source.has_audio:
        issues.append("audio presence changed")
    return issues


def render_grade(
    plan: engine.EditPlan,
    decision: GradingDecision | None = None,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
) -> dict[str, Any]:
    """Render a validated grade to a separate output, then probe and atomically publish it."""
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise RenderError("no grading decision is attached to the plan")
    issues = validate_grading_decision(resolved)
    if issues:
        raise RenderError("invalid grading decision: " + "; ".join(issues))
    if not resolved.enabled or resolved.rejected:
        raise RenderError("grading decision was rejected or disabled; nothing was rendered")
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
    filter_chain = grading_filter(resolved)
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
                    "-vf", filter_chain,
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
        flags: list[str] = []
        if after.highlight_fraction > before.highlight_fraction + 0.12:
            flags.append("increased highlight clipping")
        if after.shadow_fraction > before.shadow_fraction + 0.12:
            flags.append("increased shadow clipping")
        if abs(after.luma_mean - before.luma_mean) > 35.0:
            flags.append("large brightness shift")
        if min(before.luma_mean, after.luma_mean) > 25.0 and abs(after.saturation_mean - before.saturation_mean) > 45.0:
            flags.append("large saturation shift")

        elapsed = time.perf_counter() - started
        temporary.replace(final_path)
        return {
            "source": str(source_path),
            "output": str(final_path),
            "plan_id": plan.id,
            "profile": resolved.profile,
            "parameters": resolved.to_dict(),
            "filter": filter_chain,
            "encoder": encoder_used,
            "audio_mode": audio_mode,
            "elapsed_seconds": _r(elapsed),
            "input_duration": source_info.duration,
            "output_duration": output_info.duration,
            "input_resolution": [source_info.video_width, source_info.video_height],
            "output_resolution": [output_info.video_width, output_info.video_height],
            "input_fps": source_info.video_frame_rate,
            "output_fps": output_info.video_frame_rate,
            "input_has_audio": source_info.has_audio,
            "output_has_audio": output_info.has_audio,
            "input_stats": before.to_dict(),
            "output_stats": after.to_dict(),
            "quality_flags": flags,
        }
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
