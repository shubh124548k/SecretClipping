"""Optional, evidence-based coordination between reliable audio evidence and visual operations.

This is Phase 7 only. It is an isolated decision layer for an already-generated
Phase 1 plan: it reuses the bounded Stage 3 audio extractor and the existing
Phase 2-6 decision readers, never replaces audio processing, never edits
captions/transcripts/subtitles, never invents events, and never forces an edit at
an unreliable beat. It is disabled unless explicitly invoked with a non-``off``
profile and is not connected to the UI, API, jobs, export or re-edit routes.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
import subprocess
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import audio_evidence
import cinematic_grade
import cinematic_transition
import dynamic_motion
import evidence as evidence_module
import media_probe
import postclip_engine as engine
import professional_finishing
import storage
import timeline
from action_effects import EffectsDecision
from evidence import EvidenceRecord, EvidenceStatus, EvidenceType

INTEGRATION_VERSION = 1
INTEGRATION_KEY = "postclip_audio_visual"
PROFILES = frozenset({"off", "conservative", "rhythm", "speech_safe"})
OPERATIONS = frozenset({
    "grading", "motion", "transitions", "effects", "finishing",
    "subtitles", "facecam", "gameplay",
})
ACTIONS = frozenset({"allow", "protect", "retain"})
EVENT_TYPES = frozenset({"silence", "low_activity", "quiet_to_loud", "peak"})
SPAN_KINDS = frozenset({"word", "subtitle", "facecam", "gameplay"})
AUDIO_STATUSES = frozenset(item.value for item in EvidenceStatus) | {"disabled"}
MAX_CHUNKS = 64
MAX_WINDOWS = 4096
MAX_EVENTS = 96
MAX_SPANS = 256
MAX_DIRECTIVES = 64
MAX_SYNC_CHECKS = 64
MAX_REASONS = 64
DEFAULT_CHUNK_SECONDS = 30.0
DEFAULT_OVERLAP_SECONDS = 0.5
MIN_RELIABLE_BEATS = 4
MIN_BEAT_SPACING = 0.25
MAX_BEAT_SPACING = 1.50
MAX_BEAT_CV = 0.18
MAX_BEAT_AMPLITUDE_RATIO = 4.0
MAX_SPEECH_OVERLAP = 0.20
PROTECTION_MARGIN = 0.10
MAX_TIMELINE_DRIFT = 0.05
MAX_NAME_LENGTH = 120
MAX_TEXT_LENGTH = 500
_NAME = __import__("re").compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")


class IntegrationError(engine.PostClipError):
    """Base class for isolated Phase 7 failures."""


class AnalysisError(IntegrationError):
    """Raised when bounded audio evidence cannot be collected or trusted."""


class DecisionError(IntegrationError, ValueError):
    """Raised for invalid explicit configuration or tampered decisions."""


class RenderError(IntegrationError):
    """Raised when an explicit isolated render boundary fails."""


def _r(value: float) -> float:
    return round(float(value), 6)


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, float(value)))


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionError(f"{label} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise DecisionError(f"{label} must be a finite number")
    return number


def _integer(value: Any, label: str, low: int | None = None, high: int | None = None) -> int:
    number = _finite(value, label)
    if not number.is_integer():
        raise DecisionError(f"{label} must be an integer")
    result = int(number)
    if low is not None and result < low or high is not None and result > high:
        raise DecisionError(f"{label} is outside its safe range")
    return result


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise DecisionError(f"{label} must be an object")
    return dict(value)


def _keys(data: Mapping[str, Any], allowed: set[str], label: str,
          required: tuple[str, ...] = ()) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise DecisionError(f"{label} has unexpected keys: {', '.join(extra)}")
    missing = sorted(set(required) - set(data))
    if missing:
        raise DecisionError(f"{label} is missing keys: {', '.join(missing)}")


def _text(value: Any, label: str, maximum: int = MAX_NAME_LENGTH) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= maximum:
        raise DecisionError(f"{label} must be a non-empty string")
    return value


def _bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise DecisionError(f"{label} must be true or false")
    return value


def _sequence(value: Any, label: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise DecisionError(f"{label} must be a list")
    return tuple(value)


def _json_safe(value: Any, label: str = "value", depth: int = 0) -> None:
    if depth > 8:
        raise DecisionError(f"{label} is nested too deeply")
    if value is None or isinstance(value, (bool, str)):
        if isinstance(value, str) and len(value) > 4000:
            raise DecisionError(f"{label} string is too long")
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DecisionError(f"{label} must be finite")
        return
    if isinstance(value, (list, tuple)):
        if len(value) > 256:
            raise DecisionError(f"{label} has too many items")
        for index, item in enumerate(value):
            _json_safe(item, f"{label}[{index}]", depth + 1)
        return
    if isinstance(value, Mapping):
        if len(value) > 128:
            raise DecisionError(f"{label} has too many keys")
        for key, item in value.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 80:
                raise DecisionError(f"{label} has an invalid key")
            _json_safe(item, f"{label}.{key}", depth + 1)
        return
    raise DecisionError(f"{label} must be JSON-safe")


def _interval(value: Any, label: str) -> tuple[float, float]:
    start = _finite(value[0], f"{label}.start")
    end = _finite(value[1], f"{label}.end")
    if start < 0 or end <= start:
        raise DecisionError(f"{label} must be a finite positive interval")
    return _r(start), _r(end)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class AudioEvent:
    """One measured or clearly-labelled audio observation, never a semantic claim."""

    id: str
    type: str
    start: float
    end: float
    confidence: float
    sources: tuple[str, ...]
    values: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["sources"] = list(self.sources)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "AudioEvent":
        data = _mapping(value, "audio_event")
        _keys(data, set(cls.__dataclass_fields__), "audio_event", tuple(cls.__dataclass_fields__))
        event = cls(
            id=_text(data["id"], "audio_event.id"),
            type=_text(data["type"], "audio_event.type", 40),
            start=_finite(data["start"], "audio_event.start"),
            end=_finite(data["end"], "audio_event.end"),
            confidence=_finite(data["confidence"], "audio_event.confidence"),
            sources=tuple(_text(item, "audio_event.source", 40) for item in _sequence(data["sources"], "audio_event.sources")),
            values=dict(_mapping(data["values"], "audio_event.values")),
        )
        issues = validate_audio_event(event)
        if issues:
            raise DecisionError("invalid audio event: " + "; ".join(issues))
        return event


def validate_audio_event(event: AudioEvent) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(event.id):
        issues.append("invalid audio event id")
    if event.type not in EVENT_TYPES:
        issues.append("unsupported audio event type")
    if event.start < 0 or event.end <= event.start:
        issues.append("audio event interval is invalid")
    if not 0.0 <= event.confidence <= 1.0:
        issues.append("audio event confidence is outside its safe range")
    if not event.sources or any(source not in {"audio_windows", "evidence_record"} for source in event.sources):
        issues.append("unsupported audio event source")
    try:
        _json_safe(event.values, "audio_event.values")
    except DecisionError as exc:
        issues.append(str(exc))
    return tuple(issues)


@dataclass(frozen=True)
class BeatCandidate:
    """A rhythm candidate retained only when timing and amplitude are stable."""

    id: str
    time: float
    interval: float
    confidence: float
    reliable: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "BeatCandidate":
        data = _mapping(value, "beat_candidate")
        _keys(data, set(cls.__dataclass_fields__), "beat_candidate", tuple(cls.__dataclass_fields__))
        beat = cls(
            id=_text(data["id"], "beat_candidate.id"),
            time=_finite(data["time"], "beat_candidate.time"),
            interval=_finite(data["interval"], "beat_candidate.interval"),
            confidence=_finite(data["confidence"], "beat_candidate.confidence"),
            reliable=_bool(data["reliable"], "beat_candidate.reliable"),
            reasons=tuple(_text(item, "beat_candidate.reason", 300) for item in _sequence(data["reasons"], "beat_candidate.reasons")),
        )
        issues = validate_beat_candidate(beat)
        if issues:
            raise DecisionError("invalid beat candidate: " + "; ".join(issues))
        return beat


def validate_beat_candidate(beat: BeatCandidate) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(beat.id):
        issues.append("invalid beat candidate id")
    if beat.time < 0 or not MIN_BEAT_SPACING <= beat.interval <= MAX_BEAT_SPACING + 1e-6:
        issues.append("beat candidate timing is outside its safe range")
    if not 0.0 <= beat.confidence <= 1.0:
        issues.append("beat candidate confidence is outside its safe range")
    if not beat.reasons:
        issues.append("beat candidate has no reason")
    return tuple(issues)


@dataclass(frozen=True)
class ProtectedSpan:
    """An explicit word, subtitle, facecam or gameplay interval to retain."""

    id: str
    kind: str
    start: float
    end: float
    source: str
    text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, value: Any) -> "ProtectedSpan":
        data = _mapping(value, "protected_span")
        _keys(data, set(cls.__dataclass_fields__), "protected_span", ("id", "kind", "start", "end", "source"))
        span = cls(
            id=_text(data["id"], "protected_span.id"),
            kind=_text(data["kind"], "protected_span.kind", 40),
            start=_finite(data["start"], "protected_span.start"),
            end=_finite(data["end"], "protected_span.end"),
            source=_text(data["source"], "protected_span.source", 40),
            text=_text(data.get("text", ""), "protected_span.text", MAX_TEXT_LENGTH) if data.get("text", "") else "",
        )
        issues = validate_protected_span(span)
        if issues:
            raise DecisionError("invalid protected span: " + "; ".join(issues))
        return span


def validate_protected_span(span: ProtectedSpan) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(span.id):
        issues.append("invalid protected span id")
    if span.kind not in SPAN_KINDS:
        issues.append("unsupported protected span kind")
    if span.start < 0 or span.end <= span.start:
        issues.append("protected span interval is invalid")
    if span.source not in {"explicit", "word_timestamps", "plan_metadata"}:
        issues.append("unsupported protected span source")
    return tuple(issues)


@dataclass(frozen=True)
class VisualOperation:
    """A read-only view of one existing Phase 2-6 visual operation."""

    id: str
    operation: str
    start: float
    end: float
    enabled: bool
    confidence: float
    phase: str
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "VisualOperation":
        data = _mapping(value, "visual_operation")
        _keys(data, set(cls.__dataclass_fields__), "visual_operation", tuple(cls.__dataclass_fields__))
        operation = cls(
            id=_text(data["id"], "visual_operation.id"),
            operation=_text(data["operation"], "visual_operation.operation", 40),
            start=_finite(data["start"], "visual_operation.start"),
            end=_finite(data["end"], "visual_operation.end"),
            enabled=_bool(data["enabled"], "visual_operation.enabled"),
            confidence=_finite(data["confidence"], "visual_operation.confidence"),
            phase=_text(data["phase"], "visual_operation.phase", 40),
            reasons=tuple(_text(item, "visual_operation.reason", 300) for item in _sequence(data["reasons"], "visual_operation.reasons")),
        )
        issues = validate_visual_operation(operation)
        if issues:
            raise DecisionError("invalid visual operation: " + "; ".join(issues))
        return operation


def validate_visual_operation(operation: VisualOperation) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(operation.id):
        issues.append("invalid visual operation id")
    if operation.operation not in OPERATIONS:
        issues.append("unsupported visual operation")
    if operation.start < 0 or operation.end <= operation.start:
        issues.append("visual operation interval is invalid")
    if not 0.0 <= operation.confidence <= 1.0:
        issues.append("visual operation confidence is outside its safe range")
    if operation.phase not in {"phase1", "phase2", "phase3", "phase4", "phase5", "phase6", "layout"}:
        issues.append("unsupported visual operation phase")
    return tuple(issues)


@dataclass(frozen=True)
class SyncCheck:
    """One bounded audio/timeline/visual consistency check."""

    id: str
    name: str
    valid: bool
    measured: dict[str, Any]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["reasons"] = list(self.reasons)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "SyncCheck":
        data = _mapping(value, "sync_check")
        _keys(data, set(cls.__dataclass_fields__), "sync_check", tuple(cls.__dataclass_fields__))
        check = cls(
            id=_text(data["id"], "sync_check.id"),
            name=_text(data["name"], "sync_check.name", 80),
            valid=_bool(data["valid"], "sync_check.valid"),
            measured=dict(_mapping(data["measured"], "sync_check.measured")),
            reasons=tuple(_text(item, "sync_check.reason", 300) for item in _sequence(data["reasons"], "sync_check.reasons")),
        )
        issues = validate_sync_check(check)
        if issues:
            raise DecisionError("invalid sync check: " + "; ".join(issues))
        return check


def validate_sync_check(check: SyncCheck) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(check.id):
        issues.append("invalid sync check id")
    try:
        _json_safe(check.measured, "sync_check.measured")
    except DecisionError as exc:
        issues.append(str(exc))
    return tuple(issues)


@dataclass(frozen=True)
class IntegrationDirective:
    """An inspectable instruction that never changes an existing decision."""

    id: str
    operation: str
    action: str
    start: float
    end: float
    confidence: float
    sources: tuple[str, ...]
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["sources"] = list(self.sources)
        data["reasons"] = list(self.reasons)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "IntegrationDirective":
        data = _mapping(value, "integration_directive")
        _keys(data, set(cls.__dataclass_fields__), "integration_directive", tuple(cls.__dataclass_fields__))
        directive = cls(
            id=_text(data["id"], "integration_directive.id"),
            operation=_text(data["operation"], "integration_directive.operation", 40),
            action=_text(data["action"], "integration_directive.action", 40),
            start=_finite(data["start"], "integration_directive.start"),
            end=_finite(data["end"], "integration_directive.end"),
            confidence=_finite(data["confidence"], "integration_directive.confidence"),
            sources=tuple(_text(item, "integration_directive.source", 40) for item in _sequence(data["sources"], "integration_directive.sources")),
            reasons=tuple(_text(item, "integration_directive.reason", 300) for item in _sequence(data["reasons"], "integration_directive.reasons")),
        )
        issues = validate_integration_directive(directive)
        if issues:
            raise DecisionError("invalid integration directive: " + "; ".join(issues))
        return directive


def validate_integration_directive(directive: IntegrationDirective) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(directive.id):
        issues.append("invalid integration directive id")
    if directive.operation not in OPERATIONS:
        issues.append("unsupported directive operation")
    if directive.action not in ACTIONS:
        issues.append("unsupported directive action")
    if directive.start < 0 or directive.end <= directive.start:
        issues.append("directive interval is invalid")
    if not 0.0 <= directive.confidence <= 1.0:
        issues.append("directive confidence is outside its safe range")
    if not directive.sources or not directive.reasons:
        issues.append("directive has no evidence source or reason")
    return tuple(issues)


@dataclass(frozen=True)
class AudioSummary:
    """Bounded, measured audio evidence with honest absence and uncertainty."""

    source: str
    source_sha256: str
    duration: float
    status: str
    sample_rate: int
    window_seconds: float
    windows: tuple[dict[str, Any], ...]
    events: tuple[AudioEvent, ...]
    mean_rms: float | None
    peak_rms: float | None
    peak_amplitude: float | None
    band_energy: dict[str, Any]
    silence_seconds: float
    low_activity_seconds: float
    pcm_bytes_read: int
    elapsed_seconds: float
    record_ids: tuple[str, ...]
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["events"] = [item.to_dict() for item in self.events]
        data["record_ids"] = list(self.record_ids)
        data["notes"] = list(self.notes)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "AudioSummary":
        data = _mapping(value, "audio_summary")
        names = set(cls.__dataclass_fields__)
        _keys(data, names, "audio_summary", tuple(cls.__dataclass_fields__))
        summary = cls(
            source=_text(data["source"], "audio_summary.source", 1000),
            source_sha256=_text(data["source_sha256"], "audio_summary.source_sha256", 64),
            duration=_finite(data["duration"], "audio_summary.duration"),
            status=_text(data["status"], "audio_summary.status", 40),
            sample_rate=_integer(data["sample_rate"], "audio_summary.sample_rate", 1),
            window_seconds=_finite(data["window_seconds"], "audio_summary.window_seconds"),
            windows=tuple(dict(_mapping(item, "audio_summary.window")) for item in _sequence(data["windows"], "audio_summary.windows")),
            events=tuple(AudioEvent.from_mapping(item) for item in _sequence(data["events"], "audio_summary.events")),
            mean_rms=_finite(data["mean_rms"], "audio_summary.mean_rms") if data["mean_rms"] is not None else None,
            peak_rms=_finite(data["peak_rms"], "audio_summary.peak_rms") if data["peak_rms"] is not None else None,
            peak_amplitude=_finite(data["peak_amplitude"], "audio_summary.peak_amplitude") if data["peak_amplitude"] is not None else None,
            band_energy=dict(_mapping(data["band_energy"], "audio_summary.band_energy")),
            silence_seconds=_finite(data["silence_seconds"], "audio_summary.silence_seconds"),
            low_activity_seconds=_finite(data["low_activity_seconds"], "audio_summary.low_activity_seconds"),
            pcm_bytes_read=_integer(data["pcm_bytes_read"], "audio_summary.pcm_bytes_read", 0),
            elapsed_seconds=_finite(data["elapsed_seconds"], "audio_summary.elapsed_seconds"),
            record_ids=tuple(_text(item, "audio_summary.record_id", 120) for item in _sequence(data["record_ids"], "audio_summary.record_ids")),
            notes=tuple(_text(item, "audio_summary.note", 300) for item in _sequence(data["notes"], "audio_summary.notes")),
        )
        issues = validate_audio_summary(summary)
        if issues:
            raise DecisionError("invalid audio summary: " + "; ".join(issues))
        return summary


def validate_audio_summary(summary: AudioSummary) -> tuple[str, ...]:
    issues: list[str] = []
    if summary.duration <= 0 or summary.sample_rate <= 0 or summary.window_seconds <= 0:
        issues.append("audio summary has invalid timing properties")
    if summary.status not in AUDIO_STATUSES:
        issues.append("unsupported audio evidence status")
    if len(summary.windows) > MAX_WINDOWS or len(summary.events) > MAX_EVENTS:
        issues.append("audio summary exceeds bounded event limits")
    for window in summary.windows:
        if set(window) != {"start", "end", "rms", "peak", "bands"}:
            issues.append("audio summary window has invalid fields")
            break
        try:
            start = _finite(window["start"], "window.start")
            end = _finite(window["end"], "window.end")
            _finite(window["rms"], "window.rms")
            _finite(window["peak"], "window.peak")
            _json_safe(window["bands"], "window.bands")
        except DecisionError as exc:
            issues.append(str(exc))
            break
        if start < 0 or end <= start or end > summary.duration + 1e-6:
            issues.append("audio summary window is outside the source")
            break
    for event in summary.events:
        issues.extend(validate_audio_event(event))
        if event.end > summary.duration + 1e-6:
            issues.append("audio event is outside the source")
    for value in (summary.mean_rms, summary.peak_rms, summary.peak_amplitude,
                  summary.silence_seconds, summary.low_activity_seconds):
        if value is not None and value < 0:
            issues.append("audio summary measurement cannot be negative")
    if summary.elapsed_seconds < 0:
        issues.append("audio summary elapsed time cannot be negative")
    try:
        _json_safe(summary.band_energy, "audio_summary.band_energy")
    except DecisionError as exc:
        issues.append(str(exc))
    return tuple(dict.fromkeys(issues))


@dataclass(frozen=True)
class VisualContext:
    """Read-only summary of existing visual decisions and explicit layout spans."""

    source_duration: float
    timeline_duration: float
    fps: float
    width: int
    height: int
    operations: tuple[VisualOperation, ...]
    protected_spans: tuple[ProtectedSpan, ...]
    notes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["operations"] = [item.to_dict() for item in self.operations]
        data["protected_spans"] = [item.to_dict() for item in self.protected_spans]
        data["notes"] = list(self.notes)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "VisualContext":
        data = _mapping(value, "visual_context")
        _keys(data, set(cls.__dataclass_fields__), "visual_context", tuple(cls.__dataclass_fields__))
        context = cls(
            source_duration=_finite(data["source_duration"], "visual_context.source_duration"),
            timeline_duration=_finite(data["timeline_duration"], "visual_context.timeline_duration"),
            fps=_finite(data["fps"], "visual_context.fps"),
            width=_integer(data["width"], "visual_context.width", 0),
            height=_integer(data["height"], "visual_context.height", 0),
            operations=tuple(VisualOperation.from_mapping(item) for item in _sequence(data["operations"], "visual_context.operations")),
            protected_spans=tuple(ProtectedSpan.from_mapping(item) for item in _sequence(data["protected_spans"], "visual_context.protected_spans")),
            notes=tuple(_text(item, "visual_context.note", 300) for item in _sequence(data["notes"], "visual_context.notes")),
        )
        issues = validate_visual_context(context)
        if issues:
            raise DecisionError("invalid visual context: " + "; ".join(issues))
        return context


def validate_visual_context(context: VisualContext) -> tuple[str, ...]:
    issues: list[str] = []
    if context.source_duration <= 0 or context.timeline_duration <= 0 or context.fps <= 0:
        issues.append("visual context has invalid timing properties")
    if context.width <= 0 or context.height <= 0:
        issues.append("visual context has invalid dimensions")
    if len({item.id for item in context.operations}) != len(context.operations):
        issues.append("duplicate visual operation ids are not allowed")
    for operation in context.operations:
        issues.extend(validate_visual_operation(operation))
        if operation.end > context.timeline_duration + 1e-6:
            issues.append("visual operation is outside the plan timeline")
    for span in context.protected_spans:
        issues.extend(validate_protected_span(span))
        if span.end > context.source_duration + 1e-6:
            issues.append("protected span is outside the source duration")
    return tuple(dict.fromkeys(issues))


@dataclass(frozen=True)
class IntegrationDecision:
    """A versioned, inspectable Phase 7 decision; it never mutates other phases."""

    id: str
    profile: str
    enabled: bool
    rejected: bool
    source_duration: float
    timeline_duration: float
    fps: float
    sample_rate: int
    window_seconds: float
    audio_status: str
    audio_events: tuple[AudioEvent, ...]
    beats: tuple[BeatCandidate, ...]
    protected_spans: tuple[ProtectedSpan, ...]
    visual_operations: tuple[VisualOperation, ...]
    directives: tuple[IntegrationDirective, ...]
    sync_checks: tuple[SyncCheck, ...]
    reasons: tuple[str, ...]
    analysis: dict[str, Any]
    evidence: dict[str, Any]
    provenance: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["audio_events"] = [item.to_dict() for item in self.audio_events]
        data["beats"] = [item.to_dict() for item in self.beats]
        data["protected_spans"] = [item.to_dict() for item in self.protected_spans]
        data["visual_operations"] = [item.to_dict() for item in self.visual_operations]
        data["directives"] = [item.to_dict() for item in self.directives]
        data["sync_checks"] = [item.to_dict() for item in self.sync_checks]
        data["reasons"] = list(self.reasons)
        data["integration_version"] = INTEGRATION_VERSION
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "IntegrationDecision":
        data = _mapping(value, "integration_decision")
        names = set(cls.__dataclass_fields__)
        _keys(data, names | {"integration_version"}, "integration_decision", tuple(cls.__dataclass_fields__))
        version = _integer(data.get("integration_version", INTEGRATION_VERSION), "integration_decision.integration_version", 1, INTEGRATION_VERSION)
        if version != INTEGRATION_VERSION:
            raise DecisionError(f"unsupported integration decision version: {version}")
        decision = cls(
            id=_text(data["id"], "integration_decision.id"),
            profile=_text(data["profile"], "integration_decision.profile", 40),
            enabled=_bool(data["enabled"], "integration_decision.enabled"),
            rejected=_bool(data["rejected"], "integration_decision.rejected"),
            source_duration=_finite(data["source_duration"], "integration_decision.source_duration"),
            timeline_duration=_finite(data["timeline_duration"], "integration_decision.timeline_duration"),
            fps=_finite(data["fps"], "integration_decision.fps"),
            sample_rate=_integer(data["sample_rate"], "integration_decision.sample_rate", 1),
            window_seconds=_finite(data["window_seconds"], "integration_decision.window_seconds"),
            audio_status=_text(data["audio_status"], "integration_decision.audio_status", 40),
            audio_events=tuple(AudioEvent.from_mapping(item) for item in _sequence(data["audio_events"], "integration_decision.audio_events")),
            beats=tuple(BeatCandidate.from_mapping(item) for item in _sequence(data["beats"], "integration_decision.beats")),
            protected_spans=tuple(ProtectedSpan.from_mapping(item) for item in _sequence(data["protected_spans"], "integration_decision.protected_spans")),
            visual_operations=tuple(VisualOperation.from_mapping(item) for item in _sequence(data["visual_operations"], "integration_decision.visual_operations")),
            directives=tuple(IntegrationDirective.from_mapping(item) for item in _sequence(data["directives"], "integration_decision.directives")),
            sync_checks=tuple(SyncCheck.from_mapping(item) for item in _sequence(data["sync_checks"], "integration_decision.sync_checks")),
            reasons=tuple(_text(item, "integration_decision.reason", 300) for item in _sequence(data["reasons"], "integration_decision.reasons")),
            analysis=dict(_mapping(data["analysis"], "integration_decision.analysis")),
            evidence=dict(_mapping(data["evidence"], "integration_decision.evidence")),
            provenance=dict(_mapping(data["provenance"], "integration_decision.provenance")),
        )
        issues = validate_integration_decision(decision)
        if issues:
            raise DecisionError("invalid integration decision: " + "; ".join(issues))
        return decision

    def core_audio_sync(self) -> engine.AudioSyncDecision:
        """Project only an inspectable intent; never shift or stretch audio."""
        reliable = bool(self.enabled and any(item.reliable for item in self.beats))
        if not self.enabled:
            mode = "none"
        elif reliable and self.profile == "rhythm":
            mode = "beat"
        elif self.profile == "speech_safe" and any(item.kind == "word" for item in self.protected_spans):
            mode = "voice"
        elif self.profile == "conservative" and any(
            item.type == "quiet_to_loud" and item.confidence >= 0.45 for item in self.audio_events
        ):
            mode = "transient"
        else:
            mode = "none"
        confidence = max((item.confidence for item in self.beats if item.reliable), default=0.0)
        if mode == "transient":
            confidence = max((item.confidence for item in self.audio_events
                              if item.type == "quiet_to_loud"), default=0.0)
        if mode == "voice":
            confidence = 0.70
        return engine.AudioSyncDecision(
            enabled=self.enabled and mode != "none",
            mode=mode,
            sensitivity=_r(_clamp(confidence, 0.0, 1.0)),
            offset=0.0,
            max_shift=0.0,
            source="clip_audio",
        )

    def render_gate(self) -> dict[str, bool]:
        """Return which existing operations an explicit proof render may include."""
        gate = {operation: False for operation in OPERATIONS}
        protected: set[str] = set()
        for directive in self.directives:
            if directive.action == "protect":
                if directive.operation in {"motion", "transitions", "effects"}:
                    protected.add(directive.operation)
                continue
            if directive.action in {"allow", "retain"}:
                gate[directive.operation] = True
        for operation in protected:
            gate[operation] = False
        return gate


def validate_integration_decision(decision: IntegrationDecision) -> tuple[str, ...]:
    issues: list[str] = []
    if not _NAME.fullmatch(decision.id):
        issues.append("invalid integration decision id")
    if decision.profile not in PROFILES:
        issues.append("unsupported integration profile")
    if decision.rejected and decision.enabled:
        issues.append("a rejected decision cannot remain enabled")
    if decision.source_duration <= 0 or decision.timeline_duration <= 0 or decision.fps <= 0:
        issues.append("integration decision has invalid timing properties")
    if decision.sample_rate <= 0 or decision.window_seconds <= 0:
        issues.append("integration decision has invalid audio properties")
    if decision.audio_status not in AUDIO_STATUSES:
        issues.append("unsupported integration audio status")
    if len(decision.audio_events) > MAX_EVENTS or len(decision.beats) > MAX_EVENTS:
        issues.append("too many audio events or beats")
    if len(decision.protected_spans) > MAX_SPANS or len(decision.visual_operations) > MAX_SPANS:
        issues.append("too many protected spans or visual operations")
    if len(decision.directives) > MAX_DIRECTIVES or len(decision.sync_checks) > MAX_SYNC_CHECKS:
        issues.append("too many directives or sync checks")
    if len(decision.reasons) > MAX_REASONS:
        issues.append("too many decision reasons")
    for item in decision.audio_events:
        issues.extend(validate_audio_event(item))
    for item in decision.beats:
        issues.extend(validate_beat_candidate(item))
    for item in decision.protected_spans:
        issues.extend(validate_protected_span(item))
    for item in decision.visual_operations:
        issues.extend(validate_visual_operation(item))
    for item in decision.directives:
        issues.extend(validate_integration_directive(item))
    for item in decision.sync_checks:
        issues.extend(validate_sync_check(item))
    for name in ("analysis", "evidence", "provenance"):
        try:
            _json_safe(getattr(decision, name), f"integration_decision.{name}")
        except DecisionError as exc:
            issues.append(str(exc))
    if set(decision.provenance) - {"measured", "inferred", "uncertain"}:
        issues.append("integration provenance has unsupported sections")
    if decision.enabled and not decision.directives:
        issues.append("an enabled decision must contain a directive")
    try:
        core = decision.core_audio_sync()
    except (DecisionError, TypeError, ValueError) as exc:
        issues.append(str(exc))
    else:
        if core.enabled and (abs(core.offset) > 1e-9 or abs(core.max_shift) > 1e-9):
            issues.append("audio sync intent must never shift audio timing")
    return tuple(dict.fromkeys(issues))


def _no_decision(
    summary: AudioSummary,
    context: VisualContext,
    profile: str,
    reasons: tuple[str, ...],
    rejected: bool = False,
    beats: tuple[BeatCandidate, ...] = (),
    sync_checks: tuple[SyncCheck, ...] = (),
) -> IntegrationDecision:
    return IntegrationDecision(
        id="integration-1", profile=profile, enabled=False, rejected=rejected,
        source_duration=summary.duration, timeline_duration=context.timeline_duration,
        fps=context.fps, sample_rate=summary.sample_rate,
        window_seconds=summary.window_seconds, audio_status=summary.status,
        audio_events=summary.events, beats=beats,
        protected_spans=context.protected_spans, visual_operations=context.operations,
        directives=(), sync_checks=sync_checks, reasons=reasons,
        analysis={
            "mean_rms": summary.mean_rms, "peak_rms": summary.peak_rms,
            "peak_amplitude": summary.peak_amplitude, "band_energy": summary.band_energy,
            "silence_seconds": summary.silence_seconds,
            "low_activity_seconds": summary.low_activity_seconds,
            "windows_analyzed": len(summary.windows), "beat_count": len(beats),
        },
        evidence={
            "audio_status": summary.status, "record_ids": list(summary.record_ids),
            "events": [item.to_dict() for item in summary.events],
            "visual_operations": [item.to_dict() for item in context.operations],
            "sync_checks": [item.to_dict() for item in sync_checks],
        },
        provenance={
            "measured": [
                f"audio status={summary.status}",
                f"windows analyzed={len(summary.windows)}",
                f"mean_rms={summary.mean_rms}",
                f"peak_amplitude={summary.peak_amplitude}",
                f"silence_seconds={summary.silence_seconds}",
                "existing visual decisions were read, not changed",
            ],
            "inferred": [
                "stable repeated onsets may support rhythm coordination",
                "explicit word and subtitle spans protect readability",
            ],
            "uncertain": [
                "measured windows are not semantic event identification",
                "a loud sound is not proof of an impact",
                "sampled evidence is not a human visual inspection",
                f"notes: {list(summary.notes)}",
            ],
        },
    )


def normalize_record_cache(cache: Any) -> dict[str, EvidenceRecord]:
    """Return an in-memory record cache keyed by deterministic evidence identity."""
    result: dict[str, EvidenceRecord] = {}
    if cache is None:
        return result
    values: Iterable[Any]
    if isinstance(cache, Mapping):
        values = cache.values()
    elif isinstance(cache, Sequence) and not isinstance(cache, (str, bytes)):
        values = cache
    else:
        raise AnalysisError("record cache must be a mapping or sequence")
    for value in values:
        record = _coerce_record(value)
        result[record.record_id] = record
    return result


def _coerce_record(value: Any) -> EvidenceRecord:
    if isinstance(value, EvidenceRecord):
        record = value
    elif isinstance(value, Mapping):
        try:
            record = EvidenceRecord.from_dict(value)
        except (TypeError, ValueError) as exc:
            raise AnalysisError(f"invalid cached evidence record: {exc}") from exc
    else:
        raise AnalysisError("cached evidence must be an EvidenceRecord or mapping")
    try:
        record.validate()
    except (TypeError, ValueError) as exc:
        raise AnalysisError(f"invalid cached evidence record: {exc}") from exc
    return record


def _source_identity(path: Path, info: media_probe.MediaInfo) -> dict[str, Any]:
    return media_probe.source_identity(
        {"path": str(path), "size": path.stat().st_size, "mtime": path.stat().st_mtime},
        info,
    )


def collect_audio_records(
    plan: engine.EditPlan,
    records: Any = None,
    cache: Any = None,
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    timeout: float = 60.0,
) -> tuple[list[EvidenceRecord], bool]:
    """Collect bounded audio records for the full source, reusing exact cached records."""
    if not isinstance(plan, engine.EditPlan):
        raise AnalysisError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan)
    try:
        source = storage.validate_within_project(Path(plan.source.path), "integration audio source")
        chunk_seconds = _finite(chunk_seconds, "chunk_seconds")
        overlap_seconds = _finite(overlap_seconds, "overlap_seconds")
        timeout = _finite(timeout, "timeout")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"integration audio source is missing: {source}")
    if chunk_seconds <= 0 or overlap_seconds < 0 or overlap_seconds >= chunk_seconds or timeout <= 0:
        raise AnalysisError("invalid bounded audio collection parameters")
    try:
        info = media_probe.probe_media(source, timeout=timeout)
    except media_probe.MediaProbeError as exc:
        raise AnalysisError(str(exc)) from exc
    if info.duration <= 0 or abs(info.duration - plan.source.duration) > 0.25:
        raise AnalysisError("audio evidence source duration does not match the plan")
    try:
        chunks = timeline.plan_timeline(info.duration, chunk_seconds, overlap_seconds, max_chunks=MAX_CHUNKS).chunks
    except ValueError as exc:
        raise AnalysisError(f"bounded audio plan rejected: {exc}") from exc
    identity = _source_identity(source, info)
    parameters = {
        "evidence_kind": "audio", "interval_source": "core",
        "sample_rate": audio_evidence.SAMPLE_RATE,
        "window_seconds": audio_evidence.WINDOW_SECONDS,
        "quiet_threshold": audio_evidence.QUIET_THRESHOLD,
        "silence_threshold": audio_evidence.SILENCE_THRESHOLD,
        "loud_threshold": audio_evidence.LOUD_THRESHOLD,
        "transition_ratio": audio_evidence.TRANSITION_RATIO,
        "timeout": timeout,
        "ffmpeg": "ffmpeg",
    }
    cached = normalize_record_cache(cache)
    supplied = [_coerce_record(item) for item in (records or ())]

    result: list[EvidenceRecord] = []
    used_ids: set[str] = set()
    reused = False
    for chunk in chunks:
        expected_parameters = _expected_parameters(parameters, chunk)
        usable: EvidenceRecord | None = None
        for record in (*supplied, *cached.values()):
            if record.record_id in used_ids:
                continue
            if _record_matches_chunk(record, identity, chunk, expected_parameters):
                usable = record
                reused = record not in supplied
                break
        if usable is None:
            try:
                usable = audio_evidence.extract_audio_evidence(
                    identity, chunk, source_identity=identity, parameters=parameters, info=info
                )
            except (TypeError, ValueError, OSError) as exc:
                raise AnalysisError(f"audio evidence extraction failed: {exc}") from exc
        try:
            usable.validate()
        except (TypeError, ValueError) as exc:
            raise AnalysisError(f"invalid audio evidence: {exc}") from exc
        used_ids.add(usable.record_id)
        result.append(usable)
    if len(result) != len(chunks):
        raise AnalysisError("audio evidence coverage is incomplete")
    for record in result:
        if record.status == EvidenceStatus.FAILED.value:
            raise AnalysisError("audio evidence failed: " + "; ".join(record.errors[:2]))
    return result, reused


def _expected_parameters(parameters: Mapping[str, Any], chunk: timeline.Chunk) -> dict[str, Any]:
    """Mirror the bounded extractor's resolved configuration for one chunk."""
    resolved = dict(parameters)
    resolved.update({"start": chunk.core_start, "end": chunk.core_end})
    return resolved


def _parameters_match(record: EvidenceRecord, expected: Mapping[str, Any]) -> bool:
    for key, value in expected.items():
        current = record.parameters.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                if abs(float(current) - float(value)) > 1e-6:
                    return False
            except (TypeError, ValueError):
                return False
        elif current != value:
            return False
    return True


def _record_matches_chunk(record: EvidenceRecord, identity: Mapping[str, Any],
                          chunk: timeline.Chunk, expected_parameters: Mapping[str, Any]) -> bool:
    if record.evidence_type != EvidenceType.AUDIO.value:
        return False
    if record.core_start != chunk.core_start or record.core_end != chunk.core_end:
        return False
    if record.start != chunk.start or record.end != chunk.end:
        return False
    if record.chunk_id != chunk.chunk_id or record.chunk_index != chunk.index:
        return False
    if not _parameters_match(record, expected_parameters):
        return False
    try:
        record_identity = media_probe.resolve_source_path(record.source_identity)
    except media_probe.MediaProbeError:
        return False
    try:
        expected_identity = media_probe.resolve_source_path(identity)
    except media_probe.MediaProbeError:
        return False
    return record_identity.resolve() == expected_identity.resolve()


def summarize_audio(plan: engine.EditPlan, records: Sequence[EvidenceRecord]) -> AudioSummary:
    """Build a bounded measurement-only audio summary from validated records."""
    if not isinstance(plan, engine.EditPlan):
        raise AnalysisError("plan must be a Phase 1 EditPlan")
    if not records:
        raise AnalysisError("no audio evidence records were supplied")
    try:
        source = storage.validate_within_project(Path(plan.source.path), "integration audio source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise AnalysisError(str(exc)) from exc
    if not source.is_file():
        raise AnalysisError(f"integration audio source is missing: {source}")
    duration = float(plan.source.duration)
    windows: list[dict[str, Any]] = []
    events: list[AudioEvent] = []
    record_ids: list[str] = []
    notes: list[str] = []
    statuses: list[str] = []
    rms_values: list[float] = []
    peak_values: list[float] = []
    band_totals: dict[str, float] = {}
    band_counts: dict[str, int] = {}
    pcm_bytes = 0
    elapsed = 0.0
    sample_rate = audio_evidence.SAMPLE_RATE
    window_seconds = audio_evidence.WINDOW_SECONDS
    seen_intervals: list[tuple[float, float]] = []
    for record in records:
        if not isinstance(record, EvidenceRecord):
            raise AnalysisError("audio evidence record has the wrong type")
        try:
            record.validate()
        except (TypeError, ValueError) as exc:
            raise AnalysisError(f"invalid audio evidence record: {exc}") from exc
        if record.evidence_type != EvidenceType.AUDIO.value:
            raise AnalysisError("non-audio evidence record was supplied")
        if record.core_start < 0 or record.core_end > duration + 1e-6:
            raise AnalysisError("audio evidence interval is outside the source")
        if any(record.core_start < end - 1e-6 and start < record.core_end - 1e-6
               for start, end in seen_intervals):
            raise AnalysisError("audio evidence intervals overlap")
        seen_intervals.append((record.core_start, record.core_end))
        statuses.append(record.status)
        elapsed += record.elapsed_seconds
        parameters = record.parameters
        sample_rate = int(parameters.get("sample_rate", sample_rate))
        window_seconds = float(parameters.get("window_seconds", window_seconds))
        pcm_bytes += int(record.measurements.get("pcm_bytes_read", 0) or 0)
        raw_windows = record.measurements.get("windows", [])
        if not isinstance(raw_windows, list):
            raise AnalysisError("audio evidence windows are malformed")
        for item in raw_windows:
            if not isinstance(item, dict):
                raise AnalysisError("audio evidence window is malformed")
            start = _finite(item.get("start"), "window.start")
            end = _finite(item.get("end"), "window.end")
            rms = _finite(item.get("rms"), "window.rms")
            peak = _finite(item.get("peak"), "window.peak")
            if start < record.core_start - 1e-6 or end > record.core_end + 1e-6:
                raise AnalysisError("audio window is outside its evidence core interval")
            bands = _mapping(item.get("bands", {}), "window.bands")
            windows.append({
                "start": _r(start), "end": _r(end), "rms": _r(rms), "peak": _r(peak),
                "bands": {key: _r(_finite(value, f"window.bands.{key}")) for key, value in bands.items()},
            })
            rms_values.append(rms)
            peak_values.append(peak)
        for index, raw_event in enumerate(record.events):
            if not isinstance(raw_event, dict):
                raise AnalysisError("audio event is malformed")
            event_type = str(raw_event.get("type", ""))
            if event_type not in EVENT_TYPES:
                continue
            start = _finite(raw_event.get("start"), "event.start")
            end = _finite(raw_event.get("end"), "event.end")
            if start < record.core_start - 1e-6 or end > record.core_end + 1e-6:
                raise AnalysisError("audio event is outside its evidence core interval")
            values = {key: value for key, value in raw_event.items() if key not in {"type", "start", "end"}}
            try:
                _json_safe(values, "audio_event.values")
            except DecisionError as exc:
                raise AnalysisError(str(exc)) from exc
            confidence = 0.85 if event_type in {"silence", "low_activity"} else (
                0.70 if event_type == "quiet_to_loud" else 0.55
            )
            events.append(AudioEvent(
                id=f"audio-{len(events) + 1:03d}", type=event_type,
                start=_r(start), end=_r(end), confidence=confidence,
                sources=("audio_windows", "evidence_record"), values=values,
            ))
        for name, value in (record.measurements.get("band_energy") or {}).items():
            if value is not None:
                band_totals[name] = band_totals.get(name, 0.0) + _finite(value, f"band_energy.{name}")
                band_counts[name] = band_counts.get(name, 0) + 1
        record_ids.append(record.record_id)
    windows.sort(key=lambda item: (item["start"], item["end"]))
    events.sort(key=lambda item: (item.start, item.type, item.id))
    if len(windows) > MAX_WINDOWS or len(events) > MAX_EVENTS:
        raise AnalysisError("bounded audio evidence limits were exceeded")
    if any(EvidenceStatus(status) == EvidenceStatus.FAILED for status in statuses):
        status = EvidenceStatus.FAILED.value
        notes.append("one or more audio evidence records failed")
    elif any(status == EvidenceStatus.DEGRADED.value for status in statuses):
        status = EvidenceStatus.DEGRADED.value
        notes.append("audio evidence is degraded")
    elif all(status == EvidenceStatus.NO_AUDIO.value for status in statuses):
        status = EvidenceStatus.NO_AUDIO.value
        notes.append("audio absence was measured, not imputed")
    elif any(status == EvidenceStatus.NO_AUDIO.value for status in statuses):
        status = EvidenceStatus.DEGRADED.value
        notes.append("audio presence changed between evidence intervals")
    else:
        status = EvidenceStatus.OK.value
    band_energy = {
        name: _r(band_totals[name] / band_counts[name]) if band_counts.get(name) else None
        for name in sorted(band_totals)
    }
    summary = AudioSummary(
        source=str(source.resolve()), source_sha256=_sha256(source), duration=duration,
        status=status, sample_rate=sample_rate, window_seconds=window_seconds,
        windows=tuple(windows), events=tuple(events),
        mean_rms=_r(sum(rms_values) / len(rms_values)) if rms_values else None,
        peak_rms=_r(max(rms_values)) if rms_values else None,
        peak_amplitude=_r(max(peak_values)) if peak_values else None,
        band_energy=band_energy,
        silence_seconds=_r(sum(
            item.end - item.start for item in events if item.type == "silence"
        )),
        low_activity_seconds=_r(sum(
            item.end - item.start for item in events if item.type == "low_activity"
        )),
        pcm_bytes_read=pcm_bytes, elapsed_seconds=_r(elapsed),
        record_ids=tuple(record_ids), notes=tuple(notes),
    )
    issues = validate_audio_summary(summary)
    if issues:
        raise AnalysisError("invalid audio summary: " + "; ".join(issues))
    return summary


def parse_protected_spans(values: Any = None, words: Any = None) -> tuple[ProtectedSpan, ...]:
    """Parse explicit layout spans and word timestamps; never infer captions."""
    spans: list[ProtectedSpan] = []
    for raw in values or ():
        span = raw if isinstance(raw, ProtectedSpan) else ProtectedSpan.from_mapping(raw)
        issues = validate_protected_span(span)
        if issues:
            raise DecisionError("invalid protected span: " + "; ".join(issues))
        spans.append(span)
    for index, raw in enumerate(words or ()):
        data = _mapping(raw, f"word_timestamps[{index}]")
        text = data.get("text", "")
        if not isinstance(text, str) or len(text) > MAX_TEXT_LENGTH:
            raise DecisionError("word timestamp text is invalid")
        start = _finite(data.get("start"), f"word_timestamps[{index}].start")
        end = _finite(data.get("end"), f"word_timestamps[{index}].end")
        span = ProtectedSpan(
            id=f"word-{index + 1:04d}", kind="word", start=_r(start), end=_r(end),
            source="word_timestamps", text=text,
        )
        issues = validate_protected_span(span)
        if issues:
            raise DecisionError("invalid word timestamp: " + "; ".join(issues))
        spans.append(span)
    if len(spans) > MAX_SPANS:
        raise DecisionError("too many protected spans")
    return tuple(spans)


def context_from_plan(plan: engine.EditPlan, protected_spans: Any = None,
                      words: Any = None) -> VisualContext:
    """Read prior Phase 2-6 decisions and explicit layout spans without changing them."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan)
    timeline_duration = _r(sum(
        segment.end - segment.start for segment in plan.timeline if segment.enabled
    ))
    operations: list[VisualOperation] = []
    notes: list[str] = []

    def add(operation: str, phase: str, start: float, end: float,
            enabled: bool, confidence: float, reason: str) -> None:
        operations.append(VisualOperation(
            id=f"visual-{len(operations) + 1:03d}-{operation}", operation=operation,
            start=_r(start), end=_r(end),
            enabled=enabled, confidence=_r(_clamp(confidence, 0.0, 1.0)),
            phase=phase, reasons=(reason,),
        ))

    try:
        grade = cinematic_grade.decision_from_plan(plan)
        motion = dynamic_motion.decision_from_plan(plan)
        transition = cinematic_transition.decision_from_plan(plan)
        effects = EffectsDecision.from_mapping(plan.metadata[action_effects_key()]) if action_effects_key() in plan.metadata else None
        finishing = professional_finishing.decision_from_plan(plan)
    except (cinematic_grade.DecisionError, dynamic_motion.DecisionError,
            cinematic_transition.DecisionError, professional_finishing.DecisionError,
            DecisionError, TypeError, ValueError) as exc:
        raise DecisionError(f"prior decision metadata is invalid: {exc}") from exc
    if grade is not None:
        add("grading", "phase2", 0.0, timeline_duration,
            grade.enabled and not grade.rejected, 1.0, "read from Phase 2 grading decision")
    else:
        add("grading", "phase1", 0.0, timeline_duration,
            plan.decisions.color_grade.enabled, 0.5, "read from Phase 1 grading field")
    if motion is not None:
        add("motion", "phase3", motion.start, motion.end,
            motion.enabled and not motion.rejected, motion.intensity,
            "read from Phase 3 motion decision")
    elif any(value for value in plan.decisions.camera.__dict__.values() if isinstance(value, bool)):
        add("motion", "phase1", 0.0, timeline_duration, True, 0.5,
            "read from Phase 1 camera field")
    if transition is not None:
        add("transitions", "phase4", transition.start, transition.end,
            transition.enabled and not transition.rejected, transition.intensity,
            "read from Phase 4 transition decision")
    for item in plan.decisions.transitions:
        if item.enabled:
            add("transitions", "phase1", item.start, item.start + item.duration,
                True, 0.5, "read from Phase 1 transition field")
    if effects is not None:
        for spec in effects.effects:
            add("effects", "phase5", spec.timeline_start, spec.timeline_end,
                effects.enabled and not effects.rejected and spec.enabled,
                spec.confidence, "read from Phase 5 effects decision")
    else:
        for item in plan.decisions.effects:
            if item.enabled:
                add("effects", "phase1", item.start, item.end, True, 0.5,
                    "read from Phase 1 effect field")
    if finishing is not None:
        add("finishing", "phase6", 0.0, timeline_duration,
            finishing.enabled and not finishing.rejected, 1.0,
            "read from Phase 6 finishing decision")
    else:
        add("finishing", "phase1", 0.0, timeline_duration,
            plan.decisions.finishing.enabled, 0.5, "read from Phase 1 finishing field")
    explicit = parse_protected_spans(protected_spans, words)
    metadata_spans = tuple(
        span for span in explicit if span.source != "word_timestamps" or span.kind == "word"
    )
    seen: set[tuple[str, float, float, str]] = set()
    unique: list[VisualOperation] = []
    for operation in operations:
        key = (operation.operation, operation.start, operation.end, operation.phase)
        if key in seen:
            continue
        seen.add(key)
        unique.append(operation)
    for span in metadata_spans:
        if span.kind in {"facecam", "gameplay"}:
            notes.append(f"{span.kind} layout retained from explicit span {span.id}")
        elif span.kind == "subtitle":
            notes.append(f"subtitle interval retained from explicit span {span.id}")
    context = VisualContext(
        source_duration=_r(plan.source.duration), timeline_duration=timeline_duration,
        fps=_r(plan.render.fps), width=plan.render.width, height=plan.render.height,
        operations=tuple(unique), protected_spans=explicit, notes=tuple(notes),
    )
    issues = validate_visual_context(context)
    if issues:
        raise DecisionError("invalid visual context: " + "; ".join(issues))
    return context


def action_effects_key() -> str:
    """Read the Phase 5 metadata key without importing a private constant."""
    return "postclip_effects"


def _merge_spans(spans: Sequence[ProtectedSpan], margin: float) -> tuple[tuple[float, float], ...]:
    intervals = [
        (_r(max(0.0, span.start - margin)), _r(span.end + margin))
        for span in spans if span.kind in {"word", "subtitle"}
    ]
    intervals.sort()
    merged: list[list[float]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1] + 1e-6:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return tuple((start, end) for start, end in merged)


def _overlaps(interval: tuple[float, float], spans: Sequence[tuple[float, float]]) -> bool:
    start, end = interval
    return any(start < span_end - 1e-6 and span_start < end - 1e-6 for span_start, span_end in spans)


def detect_beats(summary: AudioSummary, protected_spans: Sequence[ProtectedSpan] = ()) -> tuple[BeatCandidate, ...]:
    """Return stable rhythm candidates only; never force or invent a beat."""
    if summary.status != EvidenceStatus.OK.value or len(summary.windows) < MIN_RELIABLE_BEATS * 4:
        return ()
    mean_rms = summary.mean_rms or 0.0
    guard = max(mean_rms * 1.35, audio_evidence.LOUD_THRESHOLD)
    protected = _merge_spans(protected_spans, PROTECTION_MARGIN)
    onsets: list[tuple[float, float]] = []
    previous: dict[str, Any] | None = None
    for window in summary.windows:
        if previous is not None:
            rising = (
                window["rms"] >= guard
                and window["rms"] >= previous["rms"] * audio_evidence.TRANSITION_RATIO
                and previous["rms"] <= max(mean_rms * 1.20, audio_evidence.QUIET_THRESHOLD)
            )
            stamp = _r(window["start"])
            if rising and not _overlaps((stamp, stamp + summary.window_seconds), protected):
                if not onsets or stamp - onsets[-1][0] >= MIN_BEAT_SPACING:
                    onsets.append((stamp, window["rms"]))
                elif window["rms"] > onsets[-1][1]:
                    onsets[-1] = (stamp, window["rms"])
        previous = window
    if len(onsets) < MIN_RELIABLE_BEATS:
        return ()
    gaps = [onsets[index + 1][0] - onsets[index][0] for index in range(len(onsets) - 1)]
    median = statistics.median(gaps)
    if not MIN_BEAT_SPACING <= median <= MAX_BEAT_SPACING:
        return ()
    deviation = statistics.pstdev(gaps)
    cv = deviation / median if median > 0 else 1.0
    amplitudes = [value for _, value in onsets]
    ratio = max(amplitudes) / max(min(amplitudes), 1e-9)
    if cv > MAX_BEAT_CV or ratio > MAX_BEAT_AMPLITUDE_RATIO:
        return ()
    if summary.silence_seconds + summary.low_activity_seconds > summary.duration * 0.40:
        return ()
    confidence = _clamp(
        0.36 + 0.28 * (1.0 - cv / MAX_BEAT_CV)
        + 0.16 * min(1.0, len(onsets) / 8.0)
        + 0.10 * (1.0 - min(1.0, ratio / MAX_BEAT_AMPLITUDE_RATIO)),
        0.0, 0.85,
    )
    return tuple(
        BeatCandidate(
            id=f"beat-{index + 1:03d}", time=stamp, interval=_r(median),
            confidence=_r(confidence), reliable=True,
            reasons=(
                "repeated measured RMS onsets", f"median_spacing={_r(median)}",
                f"spacing_cv={_r(cv)}", "no word or subtitle overlap",
            ),
        )
        for index, (stamp, _) in enumerate(onsets)
    )


def _source_to_timeline(plan: engine.EditPlan, stamp: float) -> float | None:
    for segment in plan.timeline:
        if not segment.enabled:
            continue
        if segment.source_start - 1e-6 <= stamp <= segment.source_end + 1e-6:
            return _r(segment.start + (stamp - segment.source_start))
    return None


def validate_sync(
    plan: engine.EditPlan,
    summary: AudioSummary,
    context: VisualContext,
    beats: Sequence[BeatCandidate],
) -> tuple[SyncCheck, ...]:
    """Validate timing, boundaries, frame rate and sample timing before any render."""
    checks: list[SyncCheck] = []
    frame_duration = 1.0 / max(context.fps, 1e-9)
    tolerance = max(MIN_BEAT_SPACING, frame_duration, MAX_TIMELINE_DRIFT)

    def add(name: str, valid: bool, measured: dict[str, Any], reasons: Sequence[str]) -> None:
        check = SyncCheck(
            id=f"sync-{len(checks) + 1:03d}", name=name, valid=bool(valid),
            measured=dict(measured), reasons=tuple(reasons),
        )
        try:
            _json_safe(check.measured, "sync_check.measured")
        except DecisionError as exc:
            check = replace(check, valid=False, reasons=tuple(check.reasons) + (str(exc),))
        checks.append(check)

    plan_issues = engine.validate_plan(plan)
    add("plan", not plan_issues, {"issues": list(plan_issues)}, plan_issues or ("plan passed Phase 1 validation",))
    enabled_segments = tuple(segment for segment in plan.timeline if segment.enabled)
    full_timeline = bool(
        enabled_segments
        and len(enabled_segments) == 1
        and abs(enabled_segments[0].start) <= 1e-6
        and abs(enabled_segments[0].end - plan.source.duration) <= 1e-6
        and abs(enabled_segments[0].source_start) <= 1e-6
        and abs(enabled_segments[0].source_end - plan.source.duration) <= 1e-6
        and abs(context.timeline_duration - context.source_duration) <= tolerance
    )
    add("full_timeline", full_timeline,
        {"source_duration": _r(plan.source.duration),
         "timeline_duration": context.timeline_duration,
         "enabled_segments": len(enabled_segments)},
        ("Phase 7 requires a full-duration untrimmed plan",) if full_timeline
        else ("trimmed or multi-segment plans are outside this isolated render boundary",))
    if summary.status in {EvidenceStatus.NO_AUDIO.value, "disabled"}:
        add("audio_coverage", True,
            {"source_duration": summary.duration, "covered_seconds": 0.0, "intervals": 0,
             "skipped": True},
            ("audio coverage measurement intentionally skipped; no audio was analyzed",))
    else:
        intervals = _record_intervals(summary, plan.source.duration)
        covered = sum(end - start for start, end in intervals)
        add("audio_coverage", abs(covered - summary.duration) <= tolerance,
            {"source_duration": summary.duration, "covered_seconds": _r(covered),
             "intervals": len(intervals)},
            ("bounded audio records cover the source",) if abs(covered - summary.duration) <= tolerance
            else ("audio evidence does not cover the source",))
    frame_ok = context.fps > 0 and frame_duration <= 0.10 + 1e-6
    add("frame_rate", frame_ok,
        {"fps": context.fps, "frame_duration": _r(frame_duration)},
        ("frame duration is within the safe sync tolerance",) if frame_ok
        else ("frame rate is too low for safe visual timing",))
    add("sample_timing", summary.sample_rate > 0 and summary.window_seconds > 0,
        {"sample_rate": summary.sample_rate, "window_seconds": summary.window_seconds,
         "pcm_bytes_read": summary.pcm_bytes_read},
        ("audio sample timing is finite and bounded",) if summary.pcm_bytes_read >= 0
        else ("audio sample timing is invalid",))
    mapped: list[float] = []
    invalid_beats: list[str] = []
    for beat in beats:
        timeline_stamp = _source_to_timeline(plan, beat.time)
        if timeline_stamp is None:
            invalid_beats.append(f"beat {beat.id} has no timeline mapping")
        else:
            mapped.append(timeline_stamp)
    add("beat_mapping", not invalid_beats,
        {"beat_count": len(beats), "mapped_count": len(mapped)},
        invalid_beats or ("all retained beats map into a covered timeline segment",))
    visual_issues = [
        f"operation {item.id} is outside the timeline"
        for item in context.operations
        if item.start < -1e-6 or item.end > context.timeline_duration + 1e-6
    ]
    add("visual_boundaries", not visual_issues,
        {"operation_count": len(context.operations), "timeline_duration": context.timeline_duration},
        visual_issues or ("all existing visual operations are inside the plan timeline",))
    add("audio_video_offset", True,
        {"offset_seconds": 0.0, "max_shift_seconds": 0.0,
         "timeline_duration": context.timeline_duration, "source_duration": summary.duration},
        ("Phase 7 never shifts, stretches or trims audio",))
    return tuple(checks[:MAX_SYNC_CHECKS])


def _record_intervals(summary: AudioSummary, duration: float) -> tuple[tuple[float, float], ...]:
    """Derive evidence core intervals from record IDs plus windows without extra state."""
    windows = summary.windows
    if not windows:
        return ((0.0, duration),)
    intervals: list[list[float]] = []
    for window in windows:
        start, end = window["start"], window["end"]
        if intervals and start <= intervals[-1][1] + 1e-6:
            intervals[-1][1] = max(intervals[-1][1], end)
        else:
            intervals.append([start, end])
    return tuple((start, end) for start, end in intervals)


def decide_integration(
    summary: AudioSummary,
    context: VisualContext,
    profile: str = "off",
    sync_checks: Sequence[SyncCheck] = (),
) -> IntegrationDecision:
    """Decide whether reliable evidence supports coordination, or return a safe NONE."""
    if not isinstance(summary, AudioSummary):
        summary = AudioSummary.from_mapping(summary)
    if not isinstance(context, VisualContext):
        context = VisualContext.from_mapping(context)
    if profile not in PROFILES:
        raise DecisionError(f"unsupported integration profile: {profile}")
    summary_issues = validate_audio_summary(summary)
    context_issues = validate_visual_context(context)
    if summary_issues or context_issues:
        return _no_decision(
            summary, context, profile,
            ("invalid bounded evidence: " + "; ".join(summary_issues + context_issues),),
            rejected=True, sync_checks=tuple(sync_checks),
        )
    if abs(summary.duration - context.source_duration) > 0.25:
        return _no_decision(
            summary, context, profile, ("audio and visual sources have different durations",),
            rejected=True, sync_checks=tuple(sync_checks),
        )
    beats = detect_beats(summary, context.protected_spans)
    reasons: list[str] = []
    if any(not item.valid for item in sync_checks):
        return _no_decision(
            summary, context, profile, ("audio/visual timing validation failed",),
            rejected=True, beats=beats, sync_checks=tuple(sync_checks),
        )
    if profile == "off":
        return _no_decision(summary, context, profile, ("integration disabled by explicit profile",),
                            beats=beats, sync_checks=tuple(sync_checks))
    if summary.status == EvidenceStatus.FAILED.value:
        return _no_decision(summary, context, profile, ("audio evidence failed",),
                            rejected=True, beats=beats, sync_checks=tuple(sync_checks))
    if summary.status == EvidenceStatus.DEGRADED.value:
        return _no_decision(summary, context, profile, ("audio evidence is degraded",),
                            beats=beats, sync_checks=tuple(sync_checks))
    if summary.status == EvidenceStatus.NO_AUDIO.value:
        decision = _no_decision(summary, context, profile,
                                ("audio absence was measured; no timing alignment applied",),
                                beats=beats, sync_checks=tuple(sync_checks))
        directives = _retain_directives(context, ("audio absence measured",))
        return replace(decision, enabled=bool(directives), directives=directives)
    if summary.duration > 0 and (summary.silence_seconds / summary.duration) >= 0.60:
        decision = _no_decision(summary, context, profile,
                                ("mostly silent audio cannot justify visual timing changes",),
                                beats=beats, sync_checks=tuple(sync_checks))
        directives = _retain_directives(context, ("silence measured",))
        return replace(decision, enabled=bool(directives), directives=directives)
    protected = _merge_spans(context.protected_spans, PROTECTION_MARGIN)
    sources = ["audio_windows"]
    if beats:
        sources.append("measured_rhythm")
    else:
        reasons.append("no reliable beat grid; no edit will be forced at a beat")
    loud_events = [item for item in summary.events if item.type == "quiet_to_loud"]
    if loud_events:
        reasons.append("measured quiet-to-loud transitions retained as uncertain observations")
    directives: list[IntegrationDirective] = []
    for operation in context.operations:
        if not operation.enabled:
            continue
        interval = (operation.start, operation.end)
        overlapping = _overlaps(interval, protected)
        if operation.operation in {"motion", "transitions", "effects"} and overlapping:
            action = "protect"
            directive_sources = tuple(sources + ["explicit_protected_span"])
            why = ("overlaps explicit word or subtitle protection; distracting visual change held")
        elif operation.operation in {"subtitles", "facecam", "gameplay"}:
            action = "retain"
            directive_sources = ("layout_context",)
            why = f"{operation.operation} layout is retained unchanged"
        else:
            action = "allow"
            directive_sources = tuple(sources)
            why = "existing visual operation retained without modification"
        confidence = operation.confidence
        if action == "allow" and beats and operation.operation == "motion":
            confidence = max(confidence, max(item.confidence for item in beats))
            why += "; stable measured rhythm supports retaining existing motion timing"
        directives.append(IntegrationDirective(
            id=f"directive-{len(directives) + 1:03d}-{operation.operation}",
            operation=operation.operation, action=action,
            start=_r(operation.start), end=_r(operation.end),
            confidence=_r(_clamp(confidence, 0.0, 1.0)), sources=directive_sources,
            reasons=(why,),
        ))
    if not directives:
        reasons.append("no enabled visual operation exists to coordinate")
    if profile == "rhythm" and not beats:
        reasons.append("rhythm profile found unreliable or insufficient rhythm evidence")
    if profile == "speech_safe" and not any(item.kind in {"word", "subtitle"} for item in context.protected_spans):
        reasons.append("speech-safe profile has no explicit word or subtitle spans")
    reasons.append("only existing Phase 2-6 operations are gated; no new effect is created")
    analysis = {
        "mean_rms": summary.mean_rms, "peak_rms": summary.peak_rms,
        "peak_amplitude": summary.peak_amplitude, "band_energy": summary.band_energy,
        "silence_seconds": summary.silence_seconds,
        "low_activity_seconds": summary.low_activity_seconds,
        "windows_analyzed": len(summary.windows), "beat_count": len(beats),
        "loud_transition_count": len(loud_events),
        "protected_intervals": [list(item) for item in protected],
    }
    decision = IntegrationDecision(
        id="integration-1", profile=profile, enabled=bool(directives), rejected=False,
        source_duration=summary.duration, timeline_duration=context.timeline_duration,
        fps=context.fps, sample_rate=summary.sample_rate,
        window_seconds=summary.window_seconds, audio_status=summary.status,
        audio_events=summary.events, beats=beats,
        protected_spans=context.protected_spans, visual_operations=context.operations,
        directives=tuple(directives[:MAX_DIRECTIVES]), sync_checks=tuple(sync_checks[:MAX_SYNC_CHECKS]),
        reasons=tuple(reasons[:MAX_REASONS]), analysis=analysis,
        evidence={
            "audio_status": summary.status, "record_ids": list(summary.record_ids),
            "events": [item.to_dict() for item in summary.events],
            "beats": [item.to_dict() for item in beats],
            "visual_operations": [item.to_dict() for item in context.operations],
            "sync_checks": [item.to_dict() for item in sync_checks],
        },
        provenance={
            "measured": [
                f"audio status={summary.status}", f"windows analyzed={len(summary.windows)}",
                f"mean_rms={summary.mean_rms}", f"peak_amplitude={summary.peak_amplitude}",
                f"silence_seconds={summary.silence_seconds}",
                f"reliable beats={len(beats)}",
                "existing visual decisions were read, not changed",
            ],
            "inferred": [
                "stable repeated onsets may support rhythm coordination",
                "explicit word and subtitle spans protect readability",
                "quiet-to-loud transitions are level changes only, not semantic impacts",
            ],
            "uncertain": [
                "measured windows are not semantic event identification",
                "a loud sound is not proof of an impact",
                "sampled evidence is not a human visual inspection",
                f"notes: {list(summary.notes)}",
            ],
        },
    )
    issues = validate_integration_decision(decision)
    if issues:
        return _no_decision(
            summary, context, profile, ("adaptive values exceeded safety limits: " + "; ".join(issues),),
            rejected=True, beats=beats, sync_checks=tuple(sync_checks),
        )
    return decision


def _retain_directives(context: VisualContext, reasons: Sequence[str]) -> tuple[IntegrationDirective, ...]:
    result: list[IntegrationDirective] = []
    for operation in context.operations:
        if not operation.enabled:
            continue
        result.append(IntegrationDirective(
            id=f"directive-{len(result) + 1:03d}-{operation.operation}",
            operation=operation.operation, action="retain",
            start=_r(operation.start), end=_r(operation.end),
            confidence=_r(operation.confidence), sources=("audio_absence",),
            reasons=(f"{reasons[0]}; existing operation retained unchanged",),
        ))
    return tuple(result[:MAX_DIRECTIVES])


def _disabled_summary(plan: engine.EditPlan) -> AudioSummary:
    """Build a truthful summary for the default off profile without analyzing audio."""
    try:
        source = storage.validate_within_project(Path(plan.source.path), "integration audio source")
    except (TypeError, ValueError, storage.StorageError) as exc:
        raise DecisionError(str(exc)) from exc
    return AudioSummary(
        source=str(source.resolve()),
        source_sha256=str(plan.source.sha256 or ""),
        duration=_r(plan.source.duration),
        status="disabled",
        sample_rate=audio_evidence.SAMPLE_RATE,
        window_seconds=audio_evidence.WINDOW_SECONDS,
        windows=(), events=(),
        mean_rms=None, peak_rms=None, peak_amplitude=None,
        band_energy={}, silence_seconds=0.0, low_activity_seconds=0.0,
        pcm_bytes_read=0, elapsed_seconds=0.0,
        record_ids=(),
        notes=("integration disabled by explicit profile; no audio analysis performed",),
    )


def decide_for_plan(
    plan: engine.EditPlan,
    profile: str = "off",
    records: Any = None,
    cache: Any = None,
    protected_spans: Any = None,
    words: Any = None,
    chunk_seconds: float = DEFAULT_CHUNK_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    timeout: float = 60.0,
) -> IntegrationDecision:
    """Analyze one explicit plan and decide whether Phase 7 coordination is justified.

    The default ``off`` profile deliberately performs no audio analysis at all.
    """
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    if profile not in PROFILES:
        raise DecisionError(f"unsupported integration profile: {profile}")
    try:
        engine.require_valid_plan(plan)
    except engine.PostClipError as exc:
        raise DecisionError(str(exc)) from exc
    if profile == "off":
        summary = _disabled_summary(plan)
        context = context_from_plan(plan, protected_spans=protected_spans, words=words)
        sync_checks = validate_sync(plan, summary, context, ())
        decision = decide_integration(summary, context, profile, sync_checks)
        evidence = dict(decision.evidence)
        evidence.update({
            "analysis_performed": False,
            "record_cache_reused": False,
            "source_sha256": summary.source_sha256,
            "pcm_bytes_read": 0,
            "elapsed_seconds": 0.0,
        })
        return replace(decision, evidence=evidence)
    collected, reused = collect_audio_records(
        plan, records=records, cache=cache, chunk_seconds=chunk_seconds,
        overlap_seconds=overlap_seconds, timeout=timeout,
    )
    summary = summarize_audio(plan, collected)
    try:
        context = context_from_plan(plan, protected_spans=protected_spans, words=words)
    except DecisionError:
        raise
    sync_checks = validate_sync(plan, summary, context, detect_beats(summary, context.protected_spans))
    decision = decide_integration(summary, context, profile, sync_checks)
    evidence = dict(decision.evidence)
    evidence["record_cache_reused"] = bool(reused)
    evidence["chunk_seconds"] = _r(chunk_seconds)
    evidence["overlap_seconds"] = _r(overlap_seconds)
    evidence["source_sha256"] = summary.source_sha256
    evidence["pcm_bytes_read"] = summary.pcm_bytes_read
    evidence["elapsed_seconds"] = summary.elapsed_seconds
    return replace(decision, evidence=evidence)


def apply_to_plan(plan: engine.EditPlan, decision: IntegrationDecision) -> engine.EditPlan:
    """Attach the decision namespaced metadata and a no-shift audio-sync intent only."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    issues = validate_integration_decision(decision)
    if issues:
        raise DecisionError("invalid integration decision: " + "; ".join(issues))
    metadata = dict(plan.metadata)
    metadata[INTEGRATION_KEY] = decision.to_dict()
    updated = replace(
        plan,
        decisions=replace(plan.decisions, audio_sync=decision.core_audio_sync()),
        metadata=metadata,
    )
    engine.require_valid_plan(updated)
    return updated


def decision_from_plan(plan: engine.EditPlan) -> IntegrationDecision | None:
    """Read and strictly cross-check Phase 7 metadata against the core plan field."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    raw = plan.metadata.get(INTEGRATION_KEY)
    if raw is None:
        return None
    decision = IntegrationDecision.from_mapping(raw)
    if plan.decisions.audio_sync != decision.core_audio_sync():
        raise DecisionError("integration metadata does not match the plan audio-sync field")
    return decision


def prepare_render(plan: engine.EditPlan, decision: IntegrationDecision | None = None,
                   output_name: str | None = None, data_root: Any = None,
                   allow_overwrite: bool = False) -> engine.RenderIntent:
    """Prepare one render boundary without running FFmpeg or writing media."""
    if not isinstance(plan, engine.EditPlan):
        raise DecisionError("plan must be a Phase 1 EditPlan")
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise DecisionError("no integration decision is attached to the plan")
    issues = validate_integration_decision(resolved)
    if issues:
        raise DecisionError("invalid integration decision: " + "; ".join(issues))
    if resolved.rejected:
        raise DecisionError("integration decision was rejected; nothing was prepared")
    if not resolved.enabled:
        raise DecisionError("integration decided no coordination; nothing was prepared")
    intent = engine.prepare_render(plan, name=output_name, data_root=data_root,
                                   allow_overwrite=allow_overwrite)
    gate = resolved.render_gate()
    return replace(
        intent,
        effects_enabled=bool(gate["motion"] or gate["grading"] or gate["finishing"]),
    )


def _filter_graph(plan: engine.EditPlan, decision: IntegrationDecision,
                  source_info: media_probe.MediaInfo):
    """Build one bounded full-clip graph from existing Phase 2/3/6 filters only."""
    gate = decision.render_gate()
    parts: list[str] = []
    finishing = None
    if gate["finishing"]:
        try:
            finishing = professional_finishing.decision_from_plan(plan)
        except professional_finishing.DecisionError as exc:
            raise RenderError(f"invalid finishing metadata on plan: {exc}") from exc
    if finishing is not None and finishing.enabled and not finishing.rejected:
        graph, label = professional_finishing._build_graph(
            plan, finishing, gate["grading"], gate["motion"]
        )
        return graph, label
    parts.append("[0:v]null[vbase]")
    label = "[vbase]"
    tail: list[str] = []
    if gate["motion"]:
        try:
            motion = dynamic_motion.decision_from_plan(plan)
        except dynamic_motion.DecisionError as exc:
            raise RenderError(f"invalid motion metadata on plan: {exc}") from exc
        if motion is not None and motion.enabled and not motion.rejected:
            chain = dynamic_motion.motion_filter(motion)
            if chain:
                tail.append(chain)
    if gate["grading"]:
        try:
            grade = cinematic_grade.decision_from_plan(plan)
        except cinematic_grade.DecisionError as exc:
            raise RenderError(f"invalid grading metadata on plan: {exc}") from exc
        if grade is not None and grade.enabled and not grade.rejected:
            chain = cinematic_grade.grading_filter(grade)
            if chain:
                tail.append(chain)
    if tail:
        parts.append(f"{label}{','.join(tail)}[vout]")
        label = "[vout]"
    del source_info
    return ";".join(parts), label


def _probe_checks(source: media_probe.MediaInfo, output: media_probe.MediaInfo,
                  expected_duration: float) -> list[str]:
    issues: list[str] = []
    if not output.has_video:
        issues.append("output has no video stream")
        return issues
    if output.video_width != source.video_width or output.video_height != source.video_height:
        issues.append("output resolution changed")
    if source.video_frame_rate > 0 and abs(output.video_frame_rate - source.video_frame_rate) > 0.25:
        issues.append("output frame rate changed")
    if abs(output.duration - expected_duration) > max(0.15, expected_duration * 0.03):
        issues.append("output duration changed")
    if output.has_audio != source.has_audio:
        issues.append("audio presence changed")
    return issues


def render_integration(
    plan: engine.EditPlan,
    decision: IntegrationDecision | None = None,
    output_name: str | None = None,
    data_root: Any = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
) -> dict[str, Any]:
    """Render one explicit isolated proof pass and validate it; no per-beat renders."""
    resolved = decision if decision is not None else decision_from_plan(plan)
    if resolved is None:
        raise RenderError("no integration decision is attached to the plan")
    issues = validate_integration_decision(resolved)
    if issues:
        raise RenderError("invalid integration decision: " + "; ".join(issues))
    if resolved.rejected:
        raise RenderError("integration decision was rejected; nothing was rendered")
    engine.require_valid_plan(plan, verify_source=True)
    enabled_segments = tuple(segment for segment in plan.timeline if segment.enabled)
    if not (
        len(enabled_segments) == 1
        and abs(enabled_segments[0].start) <= 1e-6
        and abs(enabled_segments[0].end - plan.source.duration) <= 1e-6
        and abs(enabled_segments[0].source_start) <= 1e-6
        and abs(enabled_segments[0].source_end - plan.source.duration) <= 1e-6
        and abs(resolved.timeline_duration - resolved.source_duration) <= 0.25
    ):
        raise RenderError("integration render requires a full-duration untrimmed plan")
    intent = prepare_render(plan, resolved, output_name, data_root, allow_overwrite)
    source_path = Path(intent.source_path)
    final_path = Path(intent.output_path)
    source_info = media_probe.probe_media(source_path, timeout=timeout)
    if not source_info.has_video or source_info.video_width <= 0 or source_info.video_height <= 0:
        raise RenderError("source video stream is unusable")
    if (source_info.video_width, source_info.video_height) != (plan.render.width, plan.render.height):
        raise RenderError("integration render requires plan dimensions to match the source")
    if abs(source_info.duration - resolved.source_duration) > 0.2:
        raise RenderError("integration decision duration does not match the source")
    graph, video_label = _filter_graph(plan, resolved, source_info)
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
    gate = resolved.render_gate()
    try:
        for encoder_args in __import__("encoders").h264(cq=plan.render.crf, x264_preset=plan.render.preset):
            audio_modes = (
                [["-c:a", "copy"], ["-c:a", "aac", "-b:a", "128k"]]
                if source_info.has_audio else [[]]
            )
            for audio_args in audio_modes:
                command = [
                    "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                    "-i", str(source_path), "-filter_complex", graph, "-map", video_label,
                ]
                if source_info.has_audio:
                    command += ["-map", "0:a:0"]
                command += [
                    *audio_args, *encoder_args,
                    "-pix_fmt", plan.render.pixel_format,
                    "-threads", str(max(1, min(4, int(plan.processing.threads or 2)))),
                    "-movflags", "+faststart", str(temporary),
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
        probe_issues = _probe_checks(source_info, output_info, resolved.timeline_duration)
        if probe_issues:
            raise RenderError("output validation failed: " + "; ".join(probe_issues))
        decode = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(temporary),
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
        if decode.returncode != 0:
            raise RenderError("output failed full decode validation: " + (decode.stderr or "").strip()[-1000:])
        source_hash_before = _sha256(source_path)
        if source_hash_before != plan.source.sha256 and plan.source.sha256:
            raise RenderError("source hash changed before publish")
        temporary.replace(final_path)
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
    return {
        "output_path": str(final_path),
        "source_path": str(source_path),
        "source_sha256": _sha256(source_path),
        "encoder": encoder_used,
        "audio_mode": audio_mode,
        "gate": gate,
        "filter_graph": graph,
        "video_label": video_label,
        "source_duration": source_info.duration,
        "output_duration": output_info.duration,
        "source_resolution": [source_info.video_width, source_info.video_height],
        "output_resolution": [output_info.video_width, output_info.video_height],
        "source_fps": source_info.video_frame_rate,
        "output_fps": output_info.video_frame_rate,
        "probe_checks": _probe_checks(source_info, output_info, resolved.timeline_duration),
        "full_decode_ok": True,
        "elapsed_seconds": _r(time.perf_counter() - started),
        "partial_artifacts": [
            str(path) for path in final_path.parent.glob(f".{final_path.stem}.*.partial.mp4")
        ],
    }


__all__ = [
    "INTEGRATION_VERSION", "INTEGRATION_KEY", "PROFILES", "OPERATIONS", "ACTIONS",
    "IntegrationError", "AnalysisError", "DecisionError", "RenderError",
    "AudioEvent", "BeatCandidate", "ProtectedSpan", "VisualOperation", "SyncCheck",
    "IntegrationDirective", "AudioSummary", "VisualContext", "IntegrationDecision",
    "normalize_record_cache", "collect_audio_records", "summarize_audio",
    "parse_protected_spans", "context_from_plan", "detect_beats", "validate_sync",
    "decide_integration", "decide_for_plan", "apply_to_plan", "decision_from_plan",
    "prepare_render", "render_integration",
]
