"""Isolated Phase 5 action-aware effects engine for already-generated clips.

This module extends the Phase 1 post-clip architecture without modifying it. It
only measures bounded audio/visual evidence, decides whether an effect is
justified, and renders explicit, validated effect proof clips through a separate
FFmpeg boundary. Phase 6 finishing effects and automatic pipeline integration are
out of scope.
"""
from __future__ import annotations

import math
import re
import struct
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

import cv2
import numpy as np

import cinematic_grade
import dynamic_motion
import encoders
import media_probe
import postclip_engine as engine
import storage

EFFECT_VERSION = 1
EFFECT_KEY = "postclip_effects"
PROFILES = frozenset({
    "auto", "subtle", "impact", "shake", "punch", "slowdown",
    "acceleration", "combined", "off",
})
KINDS = frozenset({"none", "impact", "flash", "shake", "punch", "speed_ramp"})
SPATIAL_KINDS = frozenset({"impact", "shake", "punch"})
EASINGS = frozenset({"linear", "ease_in", "ease_out", "ease_in_out"})
MARKER_SOURCES = frozenset({"verified", "audio", "visual", "inferred"})
MARKER_KINDS = frozenset({"impact", "action", "cut", "unknown"})
SPEED_PROFILES = frozenset({"slowdown", "acceleration"})
CORE_KIND = {
    "impact": "impact", "flash": "flash", "shake": "shake",
    "punch": "action", "speed_ramp": "none", "none": "none",
}
MAX_SAMPLES = 16
ANALYSIS_SIDE = 240
AUDIO_RATE = 8000
AUDIO_WINDOW = 0.25
MIN_CANDIDATES = 0
MAX_CANDIDATES = 3
MIN_SEPARATION = 1.0
MIN_WINDOW = 0.8
MAX_WINDOW = 2.0
MIN_EFFECT_SECONDS = 0.12
MAX_EFFECT_SECONDS = 0.80
MAX_SHAKE_AMPLITUDE = 0.012
MAX_PUNCH_SCALE = 1.06
MAX_IMPACT_SCALE = 1.035
MAX_SPEED_DELTA = 0.35
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,59}$")
_FORBIDDEN_PHASE6 = frozenset({"grain", "vignette", "sharpen", "halation", "letterbox", "finishing"})


class EffectsError(engine.PostClipError):
    """Base class for explicit Phase 5 failures."""


class AnalysisError(EffectsError):
    """Raised when event evidence cannot be measured safely."""


class DecisionError(EffectsError, ValueError):
    """Raised for invalid or unsafe effect decisions."""


class RenderError(EffectsError):
    """Raised when an effect render cannot be completed and validated."""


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


def _text(value: Any, label: str, maximum: int = 300) -> str:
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


def _sequence(value: Any, label: str) -> tuple[Any, ...]:
    if not isinstance(value, (list, tuple)):
        raise DecisionError(f"{label} must be a list")
    return tuple(value)


def _json_safe(value: Any, label: str, depth: int = 0) -> None:
    if depth > 10:
        raise DecisionError(f"{label} is too deeply nested")
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DecisionError(f"{label} must be finite")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _json_safe(item, f"{label}[{index}]", depth + 1)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 80:
                raise DecisionError(f"{label} has an invalid key")
            _json_safe(item, f"{label}.{key}", depth + 1)
        return
    raise DecisionError(f"{label} must be JSON-safe")


@dataclass(frozen=True)
class EventMarker:
    """A user-supplied event timestamp; never invented by this engine."""

    id: str
    time: float
    kind: str
    confidence: float
    source: str
    label: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "EventMarker":
        data = _mapping(value, "event_marker")
        allowed = set(cls.__dataclass_fields__)
        _keys(data, allowed, "event_marker", ("id", "time", "kind", "confidence", "source"))
        marker = cls(
            id=_text(data["id"], "event_marker.id", 80),
            time=_finite(data["time"], "event_marker.time"),
            kind=_text(data["kind"], "event_marker.kind", 40),
            confidence=_finite(data["confidence"], "event_marker.confidence"),
            source=_text(data["source"], "event_marker.source", 40),
            label=_text(data.get("label", ""), "event_marker.label", 200),
            metadata=dict(_mapping(data.get("metadata", {}), "event_marker.metadata")),
        )
        issues = validate_event_marker(marker)
        if issues:
            raise DecisionError("invalid event marker: " + "; ".join(issues))
        return marker


def validate_event_marker(marker: EventMarker) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(marker.id):
        issues.append("invalid event marker id")
    if marker.time < 0:
        issues.append("event marker time is negative")
    if marker.kind not in MARKER_KINDS:
        issues.append("unsupported event marker kind")
    if marker.source not in MARKER_SOURCES:
        issues.append("unsupported event marker source")
    if not 0.0 <= marker.confidence <= 1.0:
        issues.append("event marker confidence is outside its safe range")
    try:
        _json_safe(marker.metadata, "event_marker.metadata")
    except DecisionError as exc:
        issues.append(str(exc))
    return tuple(issues)


@dataclass(frozen=True)
class EventCandidate:
    """An inferred or verified candidate moment, with evidence provenance."""

    id: str
    time: float
    confidence: float
    kind: str
    sources: tuple[str, ...]
    verified: bool
    audio_score: float
    visual_score: float
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["sources"] = list(self.sources)
        data["reasons"] = list(self.reasons)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "EventCandidate":
        data = _mapping(value, "event_candidate")
        allowed = set(cls.__dataclass_fields__)
        _keys(data, allowed, "event_candidate", tuple(cls.__dataclass_fields__))
        candidate = cls(
            id=_text(data["id"], "event_candidate.id", 80),
            time=_finite(data["time"], "event_candidate.time"),
            confidence=_finite(data["confidence"], "event_candidate.confidence"),
            kind=_text(data["kind"], "event_candidate.kind", 40),
            sources=tuple(
                _text(item, "event_candidate.source", 40)
                for item in _sequence(data["sources"], "event_candidate.sources")
            ),
            verified=_bool(data["verified"], "event_candidate.verified"),
            audio_score=_finite(data["audio_score"], "event_candidate.audio_score"),
            visual_score=_finite(data["visual_score"], "event_candidate.visual_score"),
            reasons=tuple(
                _text(item, "event_candidate.reason", 300)
                for item in _sequence(data["reasons"], "event_candidate.reasons")
            ),
        )
        issues = validate_event_candidate(candidate)
        if issues:
            raise DecisionError("invalid event candidate: " + "; ".join(issues))
        return candidate


def validate_event_candidate(candidate: EventCandidate) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(candidate.id):
        issues.append("invalid event candidate id")
    if candidate.time < 0:
        issues.append("event candidate time is negative")
    if not 0.0 <= candidate.confidence <= 1.0:
        issues.append("event candidate confidence is outside its safe range")
    if candidate.kind not in MARKER_KINDS:
        issues.append("unsupported event candidate kind")
    if not candidate.sources or any(source not in MARKER_SOURCES for source in candidate.sources):
        issues.append("unsupported event candidate sources")
    if candidate.verified and "verified" not in candidate.sources:
        issues.append("verified candidate lacks a verified source")
    if not 0.0 <= candidate.audio_score <= 1.0 or not 0.0 <= candidate.visual_score <= 1.0:
        issues.append("event candidate scores are outside their safe range")
    return tuple(issues)


@dataclass(frozen=True)
class EventEvidence:
    """Bounded, measurement-only evidence summary for one clip."""

    source: str
    duration: float
    fps: float
    width: int
    height: int
    timeline_duration: float
    window: float
    window_start: float
    window_end: float
    samples: int
    audio_present: bool
    audio_rms_mean: float
    audio_rms_p95: float
    audio_flux_mean: float
    audio_flux_p95: float
    visual_diff_mean: float
    visual_diff_p95: float
    markers: tuple[EventMarker, ...] = ()
    candidates: tuple[EventCandidate, ...] = ()
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["markers"] = [item.to_dict() for item in self.markers]
        data["candidates"] = [item.to_dict() for item in self.candidates]
        data["notes"] = list(self.notes)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "EventEvidence":
        data = _mapping(value, "event_evidence")
        allowed = set(cls.__dataclass_fields__)
        _keys(data, allowed, "event_evidence", tuple(cls.__dataclass_fields__))
        evidence = cls(
            source=_text(data["source"], "event_evidence.source", 1000),
            duration=_finite(data["duration"], "event_evidence.duration"),
            fps=_finite(data["fps"], "event_evidence.fps"),
            width=int(_finite(data["width"], "event_evidence.width")),
            height=int(_finite(data["height"], "event_evidence.height")),
            timeline_duration=_finite(data["timeline_duration"], "event_evidence.timeline_duration"),
            window=_finite(data["window"], "event_evidence.window"),
            window_start=_finite(data["window_start"], "event_evidence.window_start"),
            window_end=_finite(data["window_end"], "event_evidence.window_end"),
            samples=int(_finite(data["samples"], "event_evidence.samples")),
            audio_present=_bool(data["audio_present"], "event_evidence.audio_present"),
            audio_rms_mean=_finite(data["audio_rms_mean"], "event_evidence.audio_rms_mean"),
            audio_rms_p95=_finite(data["audio_rms_p95"], "event_evidence.audio_rms_p95"),
            audio_flux_mean=_finite(data["audio_flux_mean"], "event_evidence.audio_flux_mean"),
            audio_flux_p95=_finite(data["audio_flux_p95"], "event_evidence.audio_flux_p95"),
            visual_diff_mean=_finite(data["visual_diff_mean"], "event_evidence.visual_diff_mean"),
            visual_diff_p95=_finite(data["visual_diff_p95"], "event_evidence.visual_diff_p95"),
            markers=tuple(
                EventMarker.from_mapping(item)
                for item in _sequence(data["markers"], "event_evidence.markers")
            ),
            candidates=tuple(
                EventCandidate.from_mapping(item)
                for item in _sequence(data["candidates"], "event_evidence.candidates")
            ),
            notes=tuple(
                _text(item, "event_evidence.note", 300)
                for item in _sequence(data["notes"], "event_evidence.notes")
            ),
        )
        issues = validate_event_evidence(evidence)
        if issues:
            raise DecisionError("invalid event evidence: " + "; ".join(issues))
        return evidence


def validate_event_evidence(evidence: EventEvidence) -> tuple[str, ...]:
    issues: list[str] = []
    if evidence.duration <= 0 or evidence.fps <= 0 or evidence.width <= 0 or evidence.height <= 0:
        issues.append("evidence has invalid media properties")
    if evidence.timeline_duration <= 0:
        issues.append("evidence timeline duration must be positive")
    if evidence.window < MIN_WINDOW or evidence.window > MAX_WINDOW:
        issues.append("evidence window is outside its safe range")
    if evidence.window_start < 0 or evidence.window_end > evidence.duration + 1e-6:
        issues.append("evidence window is outside the source")
    if evidence.window_end <= evidence.window_start:
        issues.append("evidence window is empty")
    if abs(evidence.window_end - evidence.window_start - evidence.window) > 1e-4:
        issues.append("evidence window duration is inconsistent")
    if evidence.samples < 3:
        issues.append("evidence has too few samples")
    for name in ("audio_rms_mean", "audio_rms_p95", "audio_flux_mean", "audio_flux_p95",
                 "visual_diff_mean", "visual_diff_p95"):
        if float(getattr(evidence, name)) < 0:
            issues.append(f"{name} cannot be negative")
    for marker in evidence.markers:
        issues.extend(validate_event_marker(marker))
        if marker.time > evidence.duration + 1e-6:
            issues.append("event marker is outside the source duration")
    for candidate in evidence.candidates:
        issues.extend(validate_event_candidate(candidate))
        if candidate.time > evidence.duration + 1e-6:
            issues.append("event candidate is outside the source duration")
    return tuple(issues)


@dataclass(frozen=True)
class EffectSpec:
    """One validated, time-bounded effect."""

    id: str
    kind: str
    source_start: float
    source_end: float
    timeline_start: float
    timeline_end: float
    duration: float
    intensity: float
    easing: str
    event_id: str
    confidence: float
    sources: tuple[str, ...]
    parameters: dict[str, Any]
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["sources"] = list(self.sources)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "EffectSpec":
        data = _mapping(value, "effect_spec")
        allowed = set(cls.__dataclass_fields__)
        _keys(data, allowed, "effect_spec", tuple(cls.__dataclass_fields__))
        spec = cls(
            id=_text(data["id"], "effect_spec.id", 80),
            kind=_text(data["kind"], "effect_spec.kind", 40),
            source_start=_finite(data["source_start"], "effect_spec.source_start"),
            source_end=_finite(data["source_end"], "effect_spec.source_end"),
            timeline_start=_finite(data["timeline_start"], "effect_spec.timeline_start"),
            timeline_end=_finite(data["timeline_end"], "effect_spec.timeline_end"),
            duration=_finite(data["duration"], "effect_spec.duration"),
            intensity=_finite(data["intensity"], "effect_spec.intensity"),
            easing=_text(data["easing"], "effect_spec.easing", 40),
            event_id=_text(data["event_id"], "effect_spec.event_id", 80),
            confidence=_finite(data["confidence"], "effect_spec.confidence"),
            sources=tuple(
                _text(item, "effect_spec.source", 40)
                for item in _sequence(data["sources"], "effect_spec.sources")
            ),
            parameters=dict(_mapping(data["parameters"], "effect_spec.parameters")),
            enabled=_bool(data["enabled"], "effect_spec.enabled"),
        )
        issues = validate_effect_spec(spec)
        if issues:
            raise DecisionError("invalid effect spec: " + "; ".join(issues))
        return spec


def validate_effect_spec(spec: EffectSpec) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(spec.id):
        issues.append("invalid effect id")
    if spec.kind not in KINDS:
        issues.append("unsupported effect kind")
    if spec.kind in _FORBIDDEN_PHASE6:
        issues.append("phase 6 finishing effects are not allowed in phase 5")
    if not spec.enabled:
        issues.append("effect specs must be enabled")
    if spec.easing not in EASINGS:
        issues.append("unsupported effect easing")
    if not 0.0 <= spec.intensity <= 1.0:
        issues.append("effect intensity is outside its safe range")
    if not 0.0 <= spec.confidence <= 1.0:
        issues.append("effect confidence is outside its safe range")
    if not spec.sources or any(source not in MARKER_SOURCES for source in spec.sources):
        issues.append("unsupported effect evidence sources")
    if spec.kind != "none":
        if spec.source_start < 0 or spec.source_end <= spec.source_start:
            issues.append("effect source interval is invalid")
        if spec.timeline_start < 0 or spec.timeline_end <= spec.timeline_start:
            issues.append("effect timeline interval is invalid")
        if abs(spec.duration - (spec.source_end - spec.source_start)) > 1e-4:
            issues.append("effect duration does not match its source interval")
        if abs(spec.duration - (spec.timeline_end - spec.timeline_start)) > 1e-4:
            issues.append("effect duration does not match its timeline interval")
        limits = {
            "impact": (0.16, 0.40), "flash": (0.08, 0.18), "shake": (0.18, 0.42),
            "punch": (0.24, 0.70), "speed_ramp": (0.30, MAX_EFFECT_SECONDS),
        }
        low, high = limits.get(spec.kind, (MIN_EFFECT_SECONDS, MAX_EFFECT_SECONDS))
        if not low - 1e-6 <= spec.duration <= high + 1e-6:
            issues.append(f"{spec.kind} duration is outside its safe range")
    try:
        _json_safe(spec.parameters, "effect_spec.parameters")
    except DecisionError as exc:
        issues.append(str(exc))
    scale = spec.parameters.get("scale")
    if scale is not None:
        try:
            value = _finite(scale, "effect_spec.parameters.scale")
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            maximum = MAX_PUNCH_SCALE if spec.kind == "punch" else MAX_IMPACT_SCALE
            if not 1.0 - 1e-6 <= value <= maximum + 1e-6:
                issues.append("effect scale is outside its safe range")
    amplitude = spec.parameters.get("amplitude")
    if amplitude is not None:
        try:
            value = _finite(amplitude, "effect_spec.parameters.amplitude")
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            if not 0.0 <= value <= MAX_SHAKE_AMPLITUDE + 1e-6:
                issues.append("shake amplitude is outside its safe range")
            shake_scale = spec.parameters.get("scale", 1.0)
            try:
                if _finite(shake_scale, "effect_spec.parameters.scale") < 1.0 + 2.0 * value + 0.002:
                    issues.append("shake scale does not provide safe crop margin")
            except DecisionError as exc:
                issues.append(str(exc))
    factor = spec.parameters.get("factor")
    if factor is not None:
        try:
            value = _finite(factor, "effect_spec.parameters.factor")
        except DecisionError as exc:
            issues.append(str(exc))
        else:
            if not 0.65 - 1e-6 <= value <= 1.35 + 1e-6:
                issues.append("speed factor is outside its safe range")
            if abs(value - 1.0) < 0.10:
                issues.append("speed factor change is too small to justify timing edits")
            if spec.kind != "speed_ramp":
                issues.append("speed factor is only valid on speed ramps")
    return tuple(issues)


@dataclass(frozen=True)
class EffectsDecision:
    """A clip-level, inspectable effects decision."""

    id: str
    profile: str
    enabled: bool
    rejected: bool
    source_duration: float
    timeline_duration: float
    fps: float
    width: int
    height: int
    window: float
    window_start: float
    window_end: float
    effects: tuple[EffectSpec, ...]
    reasons: tuple[str, ...]
    analysis: dict[str, Any]
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["effects"] = [item.to_dict() for item in self.effects]
        data["reasons"] = list(self.reasons)
        data["effect_version"] = EFFECT_VERSION
        return data

    def core_effects(self) -> tuple[engine.EventEffect, ...]:
        result: list[engine.EventEffect] = []
        for spec in self.effects:
            if spec.kind == "speed_ramp" or spec.kind == "none":
                continue
            result.append(engine.EventEffect(
                id=spec.id,
                start=spec.timeline_start,
                end=spec.timeline_end,
                kind=CORE_KIND[spec.kind],
                trigger="manual",
                intensity=spec.intensity,
                enabled=True,
                metadata={
                    "effect_version": EFFECT_VERSION,
                    "event_id": spec.event_id,
                    "sources": list(spec.sources),
                },
            ))
        return tuple(result)

    def core_speed(self) -> tuple[engine.SpeedRamp, ...]:
        for spec in self.effects:
            if spec.kind == "speed_ramp":
                return (engine.SpeedRamp(
                    id=f"{self.id}-speed",
                    start=spec.timeline_start,
                    end=spec.timeline_end,
                    factor=1.0,
                    easing="linear",
                    enabled=False,
                ),)
        return ()

    @classmethod
    def from_mapping(cls, value: Any) -> "EffectsDecision":
        data = _mapping(value, "effects_decision")
        allowed = set(cls.__dataclass_fields__) | {"effect_version"}
        _keys(data, allowed, "effects_decision", tuple(cls.__dataclass_fields__))
        version = int(_finite(data.get("effect_version", EFFECT_VERSION), "effects_decision.effect_version"))
        if version != EFFECT_VERSION:
            raise DecisionError(f"unsupported effects decision version: {version}")
        decision = cls(
            id=_text(data["id"], "effects_decision.id", 80),
            profile=_text(data["profile"], "effects_decision.profile", 40),
            enabled=_bool(data["enabled"], "effects_decision.enabled"),
            rejected=_bool(data["rejected"], "effects_decision.rejected"),
            source_duration=_finite(data["source_duration"], "effects_decision.source_duration"),
            timeline_duration=_finite(data["timeline_duration"], "effects_decision.timeline_duration"),
            fps=_finite(data["fps"], "effects_decision.fps"),
            width=int(_finite(data["width"], "effects_decision.width")),
            height=int(_finite(data["height"], "effects_decision.height")),
            window=_finite(data["window"], "effects_decision.window"),
            window_start=_finite(data["window_start"], "effects_decision.window_start"),
            window_end=_finite(data["window_end"], "effects_decision.window_end"),
            effects=tuple(
                EffectSpec.from_mapping(item)
                for item in _sequence(data["effects"], "effects_decision.effects")
            ),
            reasons=tuple(
                _text(item, "effects_decision.reason", 300)
                for item in _sequence(data["reasons"], "effects_decision.reasons")
            ),
            analysis=dict(_mapping(data["analysis"], "effects_decision.analysis")),
            evidence=dict(_mapping(data["evidence"], "effects_decision.evidence")),
        )
        issues = validate_effect_decision(decision)
        if issues:
            raise DecisionError("invalid effects decision: " + "; ".join(issues))
        return decision


def validate_effect_decision(decision: EffectsDecision) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(decision.id):
        issues.append("invalid effects decision id")
    if decision.profile not in PROFILES:
        issues.append("unsupported effects profile")
    if decision.rejected and decision.enabled:
        issues.append("a rejected decision cannot remain enabled")
    if decision.fps <= 0 or decision.source_duration <= 0 or decision.timeline_duration <= 0:
        issues.append("fps, source duration and timeline duration must be positive")
    if decision.width <= 0 or decision.height <= 0:
        issues.append("dimensions must be positive")
    elif decision.enabled and (decision.width % 2 or decision.height % 2):
        issues.append("enabled effects require even dimensions")
    if decision.window < MIN_WINDOW or decision.window > MAX_WINDOW:
        issues.append("effect proof window is outside its safe range")
    if decision.window_start < 0 or decision.window_end > decision.source_duration + 1e-6:
        issues.append("effect proof window is outside the source")
    if decision.window_end <= decision.window_start:
        issues.append("effect proof window is empty")
    if abs(decision.window_end - decision.window_start - decision.window) > 1e-4:
        issues.append("effect proof window duration is inconsistent")
    for spec in decision.effects:
        issues.extend(validate_effect_spec(spec))
        if spec.kind == "none":
            issues.append("none effects should not be stored as effect specs")
        if spec.source_start < decision.window_start - 1e-4 or spec.source_end > decision.window_end + 1e-4:
            issues.append("effect is outside its proof window")
        if spec.timeline_start < 0 or spec.timeline_end > decision.timeline_duration + 1e-6:
            issues.append("effect is outside the plan timeline")
        if not spec.sources:
            issues.append("effect has no evidence source")
        elif set(spec.sources) == {"audio"} and "verified" not in spec.sources:
            issues.append("audio peaks alone cannot justify an effect")
        minimum = {
            "auto": 0.70, "subtle": 0.40, "impact": 0.40, "shake": 0.40,
            "punch": 0.40, "slowdown": 0.50, "acceleration": 0.50,
            "combined": 0.82, "off": 1.01,
        }.get(decision.profile, 1.01)
        if spec.confidence + 1e-6 < minimum and "verified" not in spec.sources:
            issues.append("effect confidence is below the profile threshold")
    kinds = [spec.kind for spec in decision.effects]
    if len(kinds) != len(set(kinds)):
        issues.append("duplicate effect kinds are not allowed")
    if len([kind for kind in kinds if kind in SPATIAL_KINDS]) > 2:
        issues.append("too many spatial effects")
    if set(kinds) & SPATIAL_KINDS == {"impact", "punch"}:
        issues.append("impact and punch cannot be combined")
    if set(kinds) & SPATIAL_KINDS == {"punch", "shake"}:
        issues.append("punch and shake cannot be combined")
    if kinds.count("flash") > 1:
        issues.append("only one flash is allowed")
    if kinds.count("speed_ramp") > 1:
        issues.append("only one speed ramp is allowed")
    if "flash" in kinds and "speed_ramp" in kinds:
        issues.append("flash and speed ramps cannot be combined")
    for name in ("analysis", "evidence"):
        try:
            _json_safe(getattr(decision, name), f"effects_decision.{name}")
        except DecisionError as exc:
            issues.append(str(exc))
    if decision.enabled and not decision.effects:
        issues.append("an enabled decision must contain at least one effect")
    if not decision.enabled and decision.effects:
        issues.append("a disabled decision cannot contain enabled effects")
    return tuple(issues)


def _no_effects(evidence: EventEvidence, reasons: tuple[str, ...], rejected: bool = False,
                profile: str = "auto") -> EffectsDecision:
    decision = EffectsDecision(
        id="effects-1", profile=profile, enabled=False, rejected=rejected,
        source_duration=evidence.duration, timeline_duration=evidence.timeline_duration,
        fps=evidence.fps, width=evidence.width, height=evidence.height,
        window=evidence.window, window_start=_r(evidence.window_start), window_end=_r(evidence.window_end),
        effects=(), reasons=reasons,
        analysis={"candidate_count": len(evidence.candidates), "decision": "none"},
        evidence={"candidates": [item.to_dict() for item in evidence.candidates],
                  "notes": list(evidence.notes)},
    )
    return decision


def _sample_gray(capture: cv2.VideoCapture, stamp: float, size: tuple[int, int]) -> np.ndarray | None:
    capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
    ok, frame = capture.read()
    if not ok or frame is None or not getattr(frame, "size", 0):
        return None
    small = cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)


def _visual_evidence(source: Path, info: media_probe.MediaInfo, samples: int, timeout: float):
    scale = min(1.0, ANALYSIS_SIDE / float(max(info.video_width, info.video_height)))
    size = (max(2, int(info.video_width * scale)), max(2, int(info.video_height * scale)))
    count = max(4, min(MAX_SAMPLES, int(samples)))
    stamps = [info.duration * index / max(count - 1, 1) for index in range(count)]
    capture = cv2.VideoCapture(str(source))
    if not capture.isOpened():
        raise AnalysisError("OpenCV could not open the event-analysis source")
    frames: list[np.ndarray] = []
    try:
        for stamp in stamps:
            gray = _sample_gray(capture, stamp, size)
            if gray is not None:
                frames.append(gray.astype(np.float32))
    finally:
        capture.release()
    if len(frames) < 3:
        raise AnalysisError("could not sample visual evidence frames")
    diffs = [float(np.mean(cv2.absdiff(a, b))) for a, b in zip(frames, frames[1:])]
    times = [(stamps[index] + stamps[index + 1]) / 2.0 for index in range(len(diffs))]
    mean = float(np.mean(diffs))
    p95 = float(np.percentile(diffs, 95))
    return times, diffs, mean, p95, len(frames)


def _audio_evidence(source: Path, info: media_probe.MediaInfo, timeout: float):
    if not info.has_audio:
        return [], [], 0.0, 0.0, 0.0, 0.0
    command = [
        "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(source),
        "-vn", "-ac", "1", "-ar", str(AUDIO_RATE), "-f", "f32le", "pipe:1",
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AnalysisError(f"audio evidence extraction failed: {exc}") from exc
    if result.returncode != 0 or not result.stdout:
        return [], [], 0.0, 0.0, 0.0, 0.0
    raw = result.stdout
    frame_bytes = int(AUDIO_RATE * AUDIO_WINDOW * 4)
    rms: list[float] = []
    times: list[float] = []
    for index, offset in enumerate(range(0, len(raw) - frame_bytes + 1, frame_bytes)):
        values = np.frombuffer(raw[offset:offset + frame_bytes], dtype="<f4")
        if values.size:
            rms.append(float(np.sqrt(np.mean(np.square(values)))))
            times.append((index + 0.5) * AUDIO_WINDOW)
    if not rms:
        return [], [], 0.0, 0.0, 0.0, 0.0
    flux = [0.0] + [max(0.0, rms[index] - rms[index - 1]) for index in range(1, len(rms))]
    return (
        times, rms, float(np.mean(rms)), float(np.percentile(rms, 95)),
        float(np.mean(flux)), float(np.percentile(flux, 95)),
    )


def _peaks(times: list[float], scores: list[float], threshold: float, min_sep: float):
    chosen: list[tuple[float, float]] = []
    for stamp, score in zip(times, scores):
        if score < threshold:
            continue
        if chosen and stamp - chosen[-1][0] < min_sep:
            if score > chosen[-1][1]:
                chosen[-1] = (stamp, score)
            continue
        chosen.append((stamp, score))
    return chosen


def _normalise(values: list[float]) -> list[float]:
    if not values:
        return []
    top = max(values)
    if top <= 1e-9:
        return [0.0 for _ in values]
    return [_clamp(value / top, 0.0, 1.0) for value in values]


def _build_candidates(
    evidence_time: float,
    markers: tuple[EventMarker, ...],
    audio_peaks: list[tuple[float, float]],
    visual_peaks: list[tuple[float, float]],
    audio_p95: float,
    visual_p95: float,
) -> tuple[EventCandidate, ...]:
    candidates: list[EventCandidate] = []
    for marker in markers:
        candidates.append(EventCandidate(
            id=f"candidate-{marker.id}", time=marker.time, confidence=_clamp(marker.confidence, 0.0, 1.0),
            kind=marker.kind, sources=("verified",), verified=True,
            audio_score=0.0, visual_score=0.0,
            reasons=(f"verified marker {marker.id}",),
        ))
    for index, (stamp, score) in enumerate(audio_peaks):
        level = _clamp(score / max(audio_p95, 1e-6), 0.0, 1.0)
        candidates.append(EventCandidate(
            id=f"audio-{index}", time=stamp,
            confidence=_clamp(0.22 + 0.38 * level, 0.0, 0.60),
            kind="unknown", sources=("audio",), verified=False,
            audio_score=_r(level), visual_score=0.0,
            reasons=("measured audio energy change only",),
        ))
    for index, (stamp, score) in enumerate(visual_peaks):
        level = _clamp(score / max(visual_p95, 1e-6), 0.0, 1.0)
        candidates.append(EventCandidate(
            id=f"visual-{index}", time=stamp,
            confidence=_clamp(0.24 + 0.38 * level, 0.0, 0.64),
            kind="action", sources=("visual",), verified=False,
            audio_score=0.0, visual_score=_r(level),
            reasons=("measured visual motion only",),
        ))

    merged: list[EventCandidate] = []
    consumed: set[int] = set()
    for index, candidate in enumerate(candidates):
        if index in consumed:
            continue
        if candidate.verified:
            sources = list(candidate.sources)
            audio_score = candidate.audio_score
            visual_score = candidate.visual_score
            reasons = list(candidate.reasons)
            for other_index, other in enumerate(candidates):
                if other_index == index or other.verified or index in consumed:
                    continue
                if abs(other.time - candidate.time) <= 0.45:
                    for source in other.sources:
                        if source not in sources:
                            sources.append(source)
                    audio_score = max(audio_score, other.audio_score)
                    visual_score = max(visual_score, other.visual_score)
                    reasons.append(f"corroborated by {', '.join(other.sources)}")
                    consumed.add(other_index)
            merged.append(replace(
                candidate, sources=tuple(sources), audio_score=_r(audio_score),
                visual_score=_r(visual_score),
                confidence=_clamp(max(candidate.confidence, min(0.92, 0.55 + 0.20 * (audio_score + visual_score))), 0.0, 1.0),
                reasons=tuple(reasons),
            ))
            continue
        if set(candidate.sources) == {"audio"}:
            visual_match = None
            for other_index, other in enumerate(candidates):
                if other_index == index or set(other.sources) != {"visual"}:
                    continue
                if abs(other.time - candidate.time) <= 0.40:
                    visual_match = other
                    consumed.add(other_index)
                    break
            if visual_match is not None:
                kind = "impact" if candidate.audio_score >= visual_match.visual_score else "action"
                merged.append(EventCandidate(
                    id=f"combined-{candidate.id}", time=(candidate.time + visual_match.time) / 2.0,
                    confidence=_clamp(0.60 + 0.20 * min(1.0, candidate.audio_score + visual_match.visual_score), 0.0, 0.86),
                    kind=kind, sources=("audio", "visual"), verified=False,
                    audio_score=candidate.audio_score, visual_score=visual_match.visual_score,
                    reasons=("audio and visual evidence agree within 0.4s",),
                ))
            else:
                merged.append(candidate)
        else:
            merged.append(candidate)

    merged = [item for item in merged if validate_event_candidate(item) == ()]
    merged.sort(key=lambda item: (item.verified, item.confidence), reverse=True)
    kept: list[EventCandidate] = []
    for candidate in merged:
        if any(abs(candidate.time - item.time) < MIN_SEPARATION for item in kept):
            continue
        kept.append(candidate)
        if len(kept) >= MAX_CANDIDATES:
            break
    return tuple(kept)


def analyze_events(
    path: Any,
    markers: Iterable[Any] = (),
    window: float = 1.20,
    samples: int = 12,
    timeout: float = 30.0,
    timeline_duration: float | None = None,
) -> EventEvidence:
    """Measure bounded audio/visual evidence; never claim a semantic event."""
    try:
        source = storage.validate_within_project(Path(path), "effects source")
        window = float(window)
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"effects source is missing: {source}")
    try:
        info = media_probe.probe_media(source, timeout=timeout)
    except media_probe.MediaProbeError as exc:
        raise AnalysisError(str(exc)) from exc
    if not info.has_video or info.video_width <= 0 or info.video_height <= 0 or info.duration <= 0:
        raise AnalysisError("effects source has no usable video stream or duration")
    if info.duration < MIN_WINDOW:
        raise AnalysisError("effects source is too short for safe analysis")
    window = _clamp(min(window, info.duration), MIN_WINDOW, min(MAX_WINDOW, info.duration))
    window_start = _clamp(info.duration / 2.0 - window / 2.0, 0.0, info.duration - window)
    window_end = window_start + window

    parsed_markers: list[EventMarker] = []
    for raw in markers or ():
        marker = raw if isinstance(raw, EventMarker) else EventMarker.from_mapping(raw)
        issues = validate_event_marker(marker)
        if issues:
            raise AnalysisError("invalid event marker: " + "; ".join(issues))
        if marker.time > info.duration + 1e-6:
            raise AnalysisError(f"event marker {marker.id} is outside the source duration")
        parsed_markers.append(marker)

    verified_markers = [item for item in parsed_markers if item.source == "verified"]
    center = max(verified_markers, key=lambda item: item.confidence).time if verified_markers else info.duration / 2.0
    window_start = _clamp(center - window / 2.0, 0.0, info.duration - window)
    window_end = window_start + window

    times, diffs, visual_mean, visual_p95, sample_count = _visual_evidence(source, info, samples, timeout)
    audio_times, audio_values, audio_mean, audio_p95, flux_mean, flux_p95 = _audio_evidence(source, info, timeout)
    visual_scores = _normalise(diffs)
    audio_scores = _normalise(audio_values)
    visual_threshold = max(4.0, visual_p95 * 0.65)
    audio_threshold = max(0.04, audio_p95 * 0.70, audio_mean * 1.4)
    visual_peaks = _peaks(times, visual_scores, 0.70, MIN_SEPARATION)
    audio_peaks = _peaks(audio_times, audio_scores, 0.72, MIN_SEPARATION)
    candidates = _build_candidates(
        info.duration, tuple(parsed_markers), audio_peaks, visual_peaks, audio_p95, visual_p95,
    )
    notes = [
        "Audio and visual measurements are evidence, not semantic proof.",
        "Unverified audio-only candidates cannot justify effects.",
    ]
    if not info.has_audio:
        notes.append("Source has no audio stream.")
    evidence = EventEvidence(
        source=str(source.resolve()), duration=_r(info.duration), fps=_r(info.video_frame_rate),
        width=int(info.video_width), height=int(info.video_height),
        timeline_duration=_r(timeline_duration if timeline_duration is not None else info.duration),
        window=_r(window), window_start=_r(window_start), window_end=_r(window_end),
        samples=sample_count,
        audio_present=bool(info.has_audio),
        audio_rms_mean=_r(audio_mean), audio_rms_p95=_r(audio_p95),
        audio_flux_mean=_r(flux_mean), audio_flux_p95=_r(flux_p95),
        visual_diff_mean=_r(visual_mean), visual_diff_p95=_r(visual_p95),
        markers=tuple(parsed_markers), candidates=candidates, notes=tuple(notes),
    )
    issues = validate_event_evidence(evidence)
    if issues:
        raise AnalysisError("invalid event evidence: " + "; ".join(issues))
    return evidence


def _effect_timing(candidate: EventCandidate, kind: str, evidence: EventEvidence):
    durations = {
        "impact": 0.28, "flash": 0.14, "shake": 0.30, "punch": 0.46, "speed_ramp": 0.60,
    }
    duration = min(durations[kind], evidence.window * 0.55)
    duration = max(MIN_EFFECT_SECONDS, _r(duration))
    start = _clamp(candidate.time - duration / 2.0, evidence.window_start, evidence.window_end - duration)
    return _r(start), _r(start + duration), duration


def _spec(
    decision_id: str,
    candidate: EventCandidate,
    kind: str,
    evidence: EventEvidence,
    intensity: float,
    parameters: dict[str, Any],
    easing: str = "ease_in_out",
) -> EffectSpec:
    start, end, duration = _effect_timing(candidate, kind, evidence)
    mapped_start = _r(start - evidence.window_start)
    mapped_end = _r(end - evidence.window_start)
    return EffectSpec(
        id=f"{decision_id}-{kind}", kind=kind, source_start=start, source_end=end,
        timeline_start=mapped_start, timeline_end=mapped_end,
        duration=duration, intensity=_r(intensity), easing=easing,
        event_id=candidate.id, confidence=candidate.confidence,
        sources=candidate.sources, parameters=dict(parameters), enabled=True,
    )


def decide_effects(evidence: EventEvidence, profile: str = "auto") -> EffectsDecision:
    """Choose restrained effects from evidence, or explicitly choose none."""
    if profile not in PROFILES:
        raise DecisionError(f"unsupported effects profile: {profile}")
    if profile == "off" or not evidence.candidates:
        return _no_effects(
            evidence,
            ("effects disabled by profile",) if profile == "off" else ("no reliable event evidence",),
            False,
            profile,
        )
    candidate = sorted(
        evidence.candidates,
        key=lambda item: (item.verified, item.confidence, item.audio_score + item.visual_score),
        reverse=True,
    )[0]
    minimum = {
        "auto": 0.70, "subtle": 0.40, "impact": 0.40, "shake": 0.40,
        "punch": 0.40, "slowdown": 0.50, "acceleration": 0.50, "combined": 0.82,
    }[profile]
    if candidate.confidence + 1e-6 < minimum and "verified" not in candidate.sources:
        return _no_effects(evidence, ("event confidence is below the profile threshold",), True, profile)
    if set(candidate.sources) == {"audio"} and "verified" not in candidate.sources:
        return _no_effects(evidence, ("audio peaks alone cannot justify an effect",), True, profile)

    intensity = _clamp(0.22 + 0.50 * candidate.confidence, 0.15, 0.74)
    if evidence.height > evidence.width:
        intensity *= 0.90
    intensity = _r(intensity)
    effects: list[EffectSpec] = []
    reasons: list[str] = []
    decision_id = "effects-1"
    verified = "verified" in candidate.sources
    combined = {"audio", "visual"}.issubset(set(candidate.sources))

    if profile in ("auto", "subtle", "impact", "combined"):
        allowed = verified or combined or profile in ("impact", "subtle")
        if allowed and (candidate.kind in ("impact", "unknown") or profile in ("impact", "subtle")):
            scale = _r(1.0 + min(MAX_IMPACT_SCALE - 1.0, 0.012 + 0.020 * intensity))
            effects.append(_spec(decision_id, candidate, "impact", evidence,
                                 intensity, {"scale": scale}, "ease_in_out"))
            reasons.append("brief restrained impact emphasis")
        if profile == "combined" and verified and candidate.confidence >= 0.92:
            amplitude = _r(min(MAX_SHAKE_AMPLITUDE, 0.002 + 0.006 * intensity))
            scale = _r(1.0 + 2.0 * amplitude + 0.006)
            effects.append(_spec(decision_id, candidate, "shake", evidence,
                                 _r(intensity * 0.65),
                                 {"amplitude": amplitude, "scale": scale, "frequency": 6.0}))
            reasons.append("very short low-amplitude shake")
            if candidate.audio_score >= 0.60 and candidate.visual_score >= 0.60:
                effects.append(_spec(decision_id, candidate, "flash", evidence,
                                     _r(0.30 + 0.20 * intensity),
                                     {"color": "white"}, "linear"))
                reasons.append("single restrained flash; no impact effect")
    elif profile == "shake":
        if verified or combined or candidate.visual_score >= 0.50:
            amplitude = _r(min(MAX_SHAKE_AMPLITUDE, 0.003 + 0.007 * intensity))
            scale = _r(1.0 + 2.0 * amplitude + 0.006)
            effects.append(_spec(decision_id, candidate, "shake", evidence,
                                 intensity, {"amplitude": amplitude, "scale": scale, "frequency": 5.5}))
            reasons.append("measured-motion shake with crop margin")
    elif profile == "punch":
        if verified or combined or candidate.visual_score >= 0.45:
            scale = _r(1.0 + min(MAX_PUNCH_SCALE - 1.0, 0.018 + 0.032 * intensity))
            effects.append(_spec(decision_id, candidate, "punch", evidence,
                                 intensity, {"scale": scale}, "ease_in_out"))
            reasons.append("smooth action punch-in and return")
    elif profile in ("slowdown", "acceleration"):
        factor = 0.75 if profile == "slowdown" else 1.25
        effects.append(_spec(decision_id, candidate, "speed_ramp", evidence,
                             intensity, {"factor": factor, "profile": profile}, "ease_in_out"))
        reasons.append(f"brief {profile} with return to normal speed")

    if not effects:
        return _no_effects(evidence, ("evidence does not justify the requested effect",), True, profile)

    window_start = evidence.window_start
    window_end = evidence.window_end
    decision = EffectsDecision(
        id=decision_id, profile=profile, enabled=True, rejected=False,
        source_duration=evidence.duration, timeline_duration=evidence.timeline_duration,
        fps=evidence.fps, width=evidence.width, height=evidence.height,
        window=evidence.window, window_start=_r(window_start), window_end=_r(window_end),
        effects=tuple(effects), reasons=tuple(reasons),
        analysis={
            "candidate_count": len(evidence.candidates),
            "selected_candidate": candidate.to_dict(),
            "decision": "effects",
        },
        evidence={"candidates": [item.to_dict() for item in evidence.candidates],
                  "notes": list(evidence.notes)},
    )
    issues = validate_effect_decision(decision)
    if issues:
        return _no_effects(evidence, ("adaptive values exceeded safety limits",), True, profile)
    return decision


def _timeline_mapping(plan: engine.EditPlan, source_start: float, source_end: float, window: float):
    """Return clamped source/timeline intervals for one source-centred effect."""
    enabled = tuple(segment for segment in plan.timeline if segment.enabled)
    for segment in enabled:
        if segment.source_start - 1e-6 <= source_start and source_end <= segment.source_end + 1e-6:
            src_start, src_end = source_start, source_end
            timeline_center = segment.start + (source_start - segment.source_start)
            timeline_start = timeline_center
            timeline_end = timeline_start + (source_end - source_start)
            if timeline_start < segment.start - 1e-6:
                shift = segment.start - timeline_start
                timeline_start += shift
                timeline_end += shift
                src_start += shift
                src_end += shift
            if timeline_end > segment.end + 1e-6:
                shift = timeline_end - segment.end
                timeline_end -= shift
                timeline_start -= shift
                src_end -= shift
                src_start -= shift
            if timeline_end - timeline_start < MIN_EFFECT_SECONDS - 1e-6:
                return None
            return _r(src_start), _r(src_end), _r(timeline_start), _r(timeline_end)
    return None


def decide_for_plan(
    plan: engine.EditPlan,
    profile: str = "auto",
    markers: Iterable[Any] = (),
    window: float = 1.20,
) -> EffectsDecision:
    """Analyze an explicitly supplied plan and decide whether effects are justified."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported effects profile: {profile}")
    try:
        source = storage.validate_within_project(Path(plan.source.path), "effects source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise DecisionError(str(exc)) from exc
    if not source.is_file():
        raise DecisionError(f"effects source is missing: {source}")
    timeline_duration = float(sum(
        segment.end - segment.start for segment in plan.timeline if segment.enabled
    ))
    evidence = analyze_events(
        source, markers=markers, window=window, timeline_duration=timeline_duration,
    )
    decision = decide_effects(evidence, profile)
    decision = replace(decision, profile=profile)
    if not decision.enabled:
        issues = validate_effect_decision(decision)
        if issues:
            raise DecisionError("invalid no-effect decision: " + "; ".join(issues))
        return decision

    updated_effects: list[EffectSpec] = []
    for spec in decision.effects:
        mapped = _timeline_mapping(plan, spec.source_start, spec.source_end, decision.window)
        if mapped is None:
            continue
        src_start, src_end, tl_start, tl_end = mapped
        updated_effects.append(replace(
            spec, source_start=src_start, source_end=src_end,
            timeline_start=tl_start, timeline_end=tl_end,
            duration=_r(src_end - src_start),
        ))
    if not updated_effects:
        return _no_effects(evidence, ("no effect fits inside a covered timeline segment",), True, profile)
    decision = replace(decision, effects=tuple(updated_effects))
    decision = replace(decision, reasons=decision.reasons + ("timeline-mapped to covered segments",))
    issues = validate_effect_decision(decision)
    if issues:
        return _no_effects(evidence, ("timeline mapping exceeded safety limits",), True, profile)
    return decision


def apply_to_plan(plan: engine.EditPlan, decision: EffectsDecision) -> engine.EditPlan:
    """Attach a validated effects decision without changing plan version or Phase 1 code."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    issues = validate_effect_decision(decision)
    if issues:
        raise DecisionError("invalid effects decision: " + "; ".join(issues))
    for spec in decision.effects:
        if not engine._covered(plan.timeline, spec.timeline_start, spec.timeline_end):
            raise DecisionError("effect is outside covered timeline segments")
    core_effects = decision.core_effects()
    core_speed = decision.core_speed()
    effect_ids = {item.id for item in core_effects}
    speed_ids = {item.id for item in core_speed}
    effects = [item for item in plan.decisions.effects if item.id not in effect_ids]
    effects.extend(core_effects)
    effects.sort(key=lambda item: (item.start, item.id))
    speeds = [item for item in plan.decisions.speed if item.id not in speed_ids]
    speeds.extend(core_speed)
    speeds.sort(key=lambda item: (item.start, item.id))
    metadata = dict(plan.metadata)
    metadata[EFFECT_KEY] = decision.to_dict()
    updated = replace(
        plan,
        decisions=replace(
            plan.decisions,
            effects=tuple(effects),
            speed=tuple(speeds),
        ),
        metadata=metadata,
    )
    engine.require_valid_plan(updated)
    return updated


def decision_from_plan(plan: engine.EditPlan) -> EffectsDecision | None:
    """Read and cross-check Phase 5 metadata against the core plan fields."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    raw = plan.metadata.get(EFFECT_KEY)
    if raw is None:
        return None
    decision = EffectsDecision.from_mapping(raw)
    expected_effects = decision.core_effects()
    expected_speed = decision.core_speed()
    for expected in expected_effects:
        matches = [item for item in plan.decisions.effects if item.id == expected.id]
        if len(matches) != 1 or matches[0] != expected:
            raise DecisionError("effects metadata does not match plan effect fields")
    for expected in expected_speed:
        matches = [item for item in plan.decisions.speed if item.id == expected.id]
        if len(matches) != 1 or matches[0] != expected:
            raise DecisionError("effects metadata does not match plan speed fields")
    return decision


def _spatial_expression(decision: EffectsDecision, fps: float) -> tuple[str, str, str]:
    """Return zoom, center-x and center-y expressions for one combined spatial effect."""
    spatial = [spec for spec in decision.effects if spec.kind in SPATIAL_KINDS]
    if not spatial:
        return "1", "0.5", "0.5"
    zoom = "1.0"
    center_x = "0.5"
    center_y = "0.5"
    for spec in spatial:
        start_frame = int(round((spec.source_start - decision.window_start) * fps))
        end_frame = int(round((spec.source_end - decision.window_start) * fps))
        start_frame = max(0, start_frame)
        end_frame = max(start_frame + 1, end_frame)
        progress = (
            f"min(max((on-{start_frame})/{max(1, end_frame - start_frame)},0),1)"
        )
        envelope = f"sin({progress}*PI)"
        if spec.kind in ("impact", "punch"):
            scale = float(spec.parameters.get("scale", 1.025))
            bump = f"(({_num(scale)}-1.0)*{envelope})"
            zoom = f"({zoom}+{bump})"
        elif spec.kind == "shake":
            amplitude = float(spec.parameters.get("amplitude", 0.004))
            scale = float(spec.parameters.get("scale", 1.0 + 2.0 * amplitude + 0.006))
            frequency = float(spec.parameters.get("frequency", 5.5))
            shake = f"({_num(amplitude)}*{envelope}*sin({_num(frequency)}*{progress}*2*PI))"
            zoom = f"max({zoom},{_num(scale)})"
            center_x = f"({center_x}+{shake})"
            center_y = f"({center_y}-{shake})"
    safe_x = f"min(max(({center_x})*iw-iw/zoom/2,0),iw-iw/zoom)"
    safe_y = f"min(max(({center_y})*ih-ih/zoom/2,0),ih-ih/zoom)"
    return zoom, safe_x, safe_y


def _flash_chain(decision: EffectsDecision) -> str:
    for spec in decision.effects:
        if spec.kind != "flash":
            continue
        start = max(0.0, spec.source_start - decision.window_start)
        rise = max(0.03, min(0.06, spec.duration / 3.0))
        fall = max(0.05, min(0.10, spec.duration - rise))
        return (
            f"fade=t=in:st={_num(start)}:d={_num(rise)}:color=white,"
            f"fade=t=out:st={_num(start + rise)}:d={_num(fall)}:color=white"
        )
    return ""


def _speed_timing(decision: EffectsDecision) -> tuple[float, float, float, float] | None:
    for spec in decision.effects:
        if spec.kind != "speed_ramp":
            continue
        factor = float(spec.parameters.get("factor", 1.0))
        start = max(0.0, spec.source_start - decision.window_start)
        end = min(decision.window, spec.source_end - decision.window_start)
        return _r(start), _r(end), float(factor), _r(end - start)
    return None


def expected_duration(decision: EffectsDecision) -> float:
    """Calculate proof duration, including any explicitly authorized speed timing."""
    base = float(decision.window_end - decision.window_start)
    timing = _speed_timing(decision)
    if timing is None:
        return base
    _, _, factor, ramp_length = timing
    return _r(base + ramp_length * (1.0 / factor - 1.0))


def effect_filter(decision: EffectsDecision, fps: float | None = None) -> str:
    """Return a bounded single-stream filter chain for spatial/flash effects."""
    issues = validate_effect_decision(decision)
    if issues:
        raise DecisionError("invalid effects decision: " + "; ".join(issues))
    if not decision.enabled:
        return ""
    rate = float(fps or decision.fps)
    zoom, center_x, center_y = _spatial_expression(decision, rate)
    chain: list[str] = []
    if zoom != "1":
        chain.append(
            "zoompan=z='" + zoom + "':x='" + center_x + "':y='" + center_y
            + f"':d=1:s={int(decision.width)}x{int(decision.height)}:fps={_num(rate)}"
        )
    flash = _flash_chain(decision)
    if flash:
        chain.append(flash)
    return ",".join(chain)


def _probe_checks(source: media_probe.MediaInfo, output: media_probe.MediaInfo,
                  target_duration: float) -> list[str]:
    issues: list[str] = []
    if not output.has_video:
        issues.append("output has no video stream")
        return issues
    if output.video_width != source.video_width or output.video_height != source.video_height:
        issues.append("output resolution changed")
    ratio_delta = abs(
        output.video_width / float(output.video_height)
        - source.video_width / float(source.video_height)
    )
    if ratio_delta > 0.01:
        issues.append("aspect ratio changed")
    if source.video_frame_rate > 0 and abs(output.video_frame_rate - source.video_frame_rate) > 0.25:
        issues.append("output frame rate changed")
    if abs(output.duration - target_duration) > max(0.15, target_duration * 0.06):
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
        count = max(3, min(MAX_SAMPLES, samples))
        for index in range(count):
            stamp = info.duration * index / max(count - 1, 1)
            capture.set(cv2.CAP_PROP_POS_MSEC, float(stamp) * 1000.0)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            frames.append(gray)
            luma.append(float(np.mean(gray)))
            band = max(1, min(gray.shape) // 50)
            edge = np.concatenate((
                gray[:band, :].ravel(), gray[-band:, :].ravel(),
                gray[:, :band].ravel(), gray[:, -band:].ravel(),
            ))
            border.append(float(np.mean(edge <= 3)))
    finally:
        capture.release()
    deltas = [float(np.mean(cv2.absdiff(a, b))) for a, b in zip(frames, frames[1:])]
    return {
        "black_frame_fraction": _r(float(np.mean([value < 8.0 for value in luma]))) if luma else 1.0,
        "border_black": _r(float(np.mean(border))) if border else 1.0,
        "luma_min": _r(min(luma)) if luma else 0.0,
        "luma_max": _r(max(luma)) if luma else 0.0,
        "max_frame_delta": _r(max(deltas)) if deltas else 0.0,
    }


def _build_graph(plan: engine.EditPlan, decision: EffectsDecision,
                 source_info: media_probe.MediaInfo,
                 include_grading: bool, include_motion: bool):
    """Build a bounded filter_complex graph and return (graph, video_label, audio_label)."""
    start = decision.window_start
    end = decision.window_end
    fps = source_info.video_frame_rate or decision.fps
    parts = [
        f"[0:v]trim=start={_num(start)}:end={_num(end)},setpts=PTS-STARTPTS[vbase]"
    ]
    video_label = "[vbase]"
    chain = effect_filter(decision, fps)
    speed = _speed_timing(decision)
    if speed is not None:
        ramp_start, ramp_end, factor, _ = speed
        setpts = (
            f"setpts='if(lt(T,{_num(ramp_start)}),PTS,"
            f"if(lt(T,{_num(ramp_end)}),"
            f"({_num(ramp_start)}+(T-{_num(ramp_start)})/{_num(factor)})/TB,"
            f"({_num(ramp_start)}+({_num(ramp_end)}-{_num(ramp_start)})/{_num(factor)}"
            f"+(T-{_num(ramp_end)}))/TB))'"
        )
        parts.append(f"{video_label}{','.join([setpts, f'fps={_num(fps)}'])}[vsped]")
        video_label = "[vsped]"
    if chain:
        parts.append(f"{video_label}{chain}[vfx]")
        video_label = "[vfx]"

    audio_label = None
    if source_info.has_audio:
        parts.append(f"[0:a]atrim=start={_num(start)}:end={_num(end)},asetpts=PTS-STARTPTS[abase]")
        audio_label = "[abase]"
        if speed is not None:
            ramp_start, ramp_end, factor, _ = speed
            if not 0.5 <= factor <= 2.0:
                raise RenderError("speed factor is outside the safe atempo range")
            parts.extend((
                "[abase]asplit=3[as0][as1][as2]",
                f"[as0]atrim=start=0:end={_num(ramp_start)},asetpts=PTS-STARTPTS[apre]",
                f"[as1]atrim=start={_num(ramp_start)}:end={_num(ramp_end)},"
                f"asetpts=PTS-STARTPTS,atempo={_num(factor)}[amid]",
                f"[as2]atrim=start={_num(ramp_end)}:end={_num(end - start)},"
                f"asetpts=PTS-STARTPTS[apost]",
                "[apre][amid][apost]concat=n=3:v=0:a=1[asped]",
            ))
            audio_label = "[asped]"

    tail: list[str] = []
    if include_motion:
        try:
            motion_decision = dynamic_motion.decision_from_plan(plan)
        except dynamic_motion.DecisionError as exc:
            raise RenderError(f"invalid motion metadata on plan: {exc}") from exc
        if motion_decision is not None and motion_decision.enabled and not motion_decision.rejected:
            motion_chain = dynamic_motion.motion_filter(motion_decision)
            if motion_chain and motion_decision.end <= expected_duration(decision) + 1e-6:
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
        parts.append(f"{video_label}{','.join(tail)}[vout]")
        video_label = "[vout]"
    return ";".join(parts), video_label, audio_label


def render_effects(
    plan: engine.EditPlan,
    decision: EffectsDecision | None = None,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
    include_grading: bool = True,
    include_motion: bool = True,
) -> dict[str, Any]:
    """Render an explicit, validated effects proof clip to a separate B: output."""
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise RenderError("no effects decision is attached to the plan")
    issues = validate_effect_decision(resolved)
    if issues:
        raise RenderError("invalid effects decision: " + "; ".join(issues))
    engine.require_valid_plan(plan, verify_source=True)
    intent = engine.prepare_render(plan, name=output_name, data_root=data_root, allow_overwrite=allow_overwrite)
    source_path = Path(intent.source_path)
    final_path = Path(intent.output_path)
    source_info = media_probe.probe_media(source_path, timeout=timeout)
    if not source_info.has_video or source_info.video_width <= 0 or source_info.video_height <= 0:
        raise RenderError("source video stream is unusable")
    if (source_info.video_width, source_info.video_height) != (plan.render.width, plan.render.height):
        raise RenderError("effects render requires plan dimensions to match the source")
    if (source_info.video_width, source_info.video_height) != (resolved.width, resolved.height):
        raise RenderError("effects decision dimensions do not match the source")
    if abs(source_info.duration - resolved.source_duration) > 0.2:
        raise RenderError("effects decision source duration does not match the source")

    graph, video_label, audio_label = _build_graph(
        plan, resolved, source_info, include_grading, include_motion
    )

    temporary = engine.resolve_output_path(
        source_path,
        f".{final_path.stem}.{uuid.uuid4().hex}.partial.mp4",
        data_root=data_root,
        create_parent=True,
    )
    target_duration = expected_duration(resolved)
    started = time.perf_counter()
    last_error = "no encoder attempt completed"
    published = False
    encoder_used = "unknown"
    try:
        for encoder_args in encoders.h264(cq=plan.render.crf, x264_preset=plan.render.preset):
            command = [
                "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                "-i", str(source_path), "-filter_complex", graph, "-map", video_label,
            ]
            if audio_label is not None:
                command += ["-map", audio_label, "-c:a", "aac", "-b:a", "128k"]
            command += [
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
            encoder_used = encoder_args[1] if len(encoder_args) > 1 else "unknown"
            published = True
            break
        if not published:
            raise RenderError(last_error)

        output_info = media_probe.probe_media(temporary, timeout=timeout)
        probe_issues = _probe_checks(source_info, output_info, target_duration)
        if probe_issues:
            raise RenderError("output validation failed: " + "; ".join(probe_issues))
        decode = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(temporary), "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
        if decode.returncode != 0:
            raise RenderError("output failed full decode validation: " + (decode.stderr or "").strip()[-1000:])

        before = _frame_metrics(source_path, timeout=timeout)
        after = _frame_metrics(temporary, timeout=timeout)
        flags: list[str] = []
        kinds = {spec.kind for spec in resolved.effects}
        if after["black_frame_fraction"] > (0.60 if "flash" in kinds else 0.25):
            flags.append("unexpected black frames")
        if after["border_black"] > before["border_black"] + 0.15:
            flags.append("black border increased")
        if after["luma_max"] > 252.0 and "flash" not in kinds:
            flags.append("possible brightness clipping")
        if after["max_frame_delta"] > 100.0 and not ({"flash", "shake"} & kinds):
            flags.append("abrupt visual discontinuity")

        elapsed = time.perf_counter() - started
        temporary.replace(final_path)
        return {
            "source": str(source_path),
            "output": str(final_path),
            "plan_id": plan.id,
            "decision_id": resolved.id,
            "profile": resolved.profile,
            "effects": [spec.to_dict() for spec in resolved.effects],
            "filter_complex": graph,
            "effect_filter": effect_filter(resolved, source_info.video_frame_rate),
            "expected_duration": target_duration,
            "output_duration": output_info.duration,
            "encoder": encoder_used,
            "audio_mode": "aac" if source_info.has_audio else "none",
            "input_resolution": [source_info.video_width, source_info.video_height],
            "output_resolution": [output_info.video_width, output_info.video_height],
            "input_aspect": _r(source_info.video_width / float(source_info.video_height)),
            "output_aspect": _r(output_info.video_width / float(output_info.video_height)),
            "input_fps": source_info.video_frame_rate,
            "output_fps": output_info.video_frame_rate,
            "input_has_audio": source_info.has_audio,
            "output_has_audio": output_info.has_audio,
            "input_frame_metrics": before,
            "output_frame_metrics": after,
            "quality_flags": flags,
            "window": {"start": resolved.window_start, "end": resolved.window_end},
            "full_decode_validated": True,
            "elapsed_seconds": _r(elapsed),
        }
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
