"""Context-aware, evidence-grounded clip boundary refinement.

This Stage 6 layer consumes Stage 5 ranked candidates together with the Stage 2-4
timeline coverage, evidence records and contextual events that support them. It
produces separate, serializable refinement records. It never rewrites a candidate,
an evidence record or a source event.

Boundaries are moved only when a contextual event region, a positive observation,
or an actually analyzed activity/pause window supports the move inside verified
coverage. Scores and confidence are bounded heuristics, not semantic confidence,
editing quality or viral-performance claims.
"""
from __future__ import annotations

import bisect
import copy
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from candidate_models import ClipCandidate, coerce_candidate
from candidate_ranking import CandidateRankingResult
from context_events import ContextEvent
from evidence import EvidenceRecord
from timeline import finite_decimal
from timeline_checkpoint import CheckpointError, canonical_hash

REFINEMENT_SCHEMA_VERSION = 1
REFINEMENT_METHOD = "context_boundary_refinement-v1"

POSITIVE_RECORD_STATUSES = frozenset({"ok", "degraded"})
PRIMARY_SIGNALS = frozenset({"audio_peak", "audio_level_change", "visual_scene_change"})
SUPPORT_SIGNALS = frozenset({"audio_activity", "visual_activity"})
VALID_CONFIDENCE_LEVELS = frozenset({"high", "medium", "low", "none"})
VALID_VALIDATION_STATUSES = frozenset({"valid", "uncertain", "incomplete", "invalid"})
TIME_TOLERANCE = 1e-6


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def _round_time(value: float) -> float:
    return round(value, 6)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _intervals_from(values: Any, name: str) -> list[tuple[float, float]]:
    if not isinstance(values, list):
        return []
    result: list[tuple[float, float]] = []
    for item in values:
        if not isinstance(item, Mapping):
            continue
        try:
            start = _finite_float(item.get("start"), name)
            end = _finite_float(item.get("end"), name)
        except (TypeError, ValueError):
            continue
        if end > start:
            result.append((start, end))
    return result


def _merge_intervals(values: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    items = sorted(
        (start, end)
        for start, end in values
        if end > start
    )
    merged: list[tuple[float, float]] = []
    for start, end in items:
        if not merged or start > merged[-1][1] + TIME_TOLERANCE:
            merged.append((start, end))
        elif end > merged[-1][1]:
            merged[-1] = (merged[-1][0], end)
    return merged


def _subtract_intervals(
    base: Iterable[tuple[float, float]],
    cuts: Iterable[tuple[float, float]],
) -> list[tuple[float, float]]:
    merged_base = _merge_intervals(base)
    merged_cuts = _merge_intervals(cuts)
    result: list[tuple[float, float]] = []
    for base_start, base_end in merged_base:
        cursor = base_start
        for cut_start, cut_end in merged_cuts:
            if cut_end <= cursor:
                continue
            if cut_start >= base_end:
                break
            if cut_start > cursor:
                result.append((cursor, min(cut_start, base_end)))
            cursor = max(cursor, cut_end)
            if cursor >= base_end:
                break
        if cursor < base_end:
            result.append((cursor, base_end))
    return _merge_intervals(result)


def _intersects(
    left: Iterable[tuple[float, float]],
    right: Iterable[tuple[float, float]],
) -> bool:
    for left_start, left_end in left:
        for right_start, right_end in right:
            if min(left_end, right_end) > max(left_start, right_start) + TIME_TOLERANCE:
                return True
    return False


def _segment_covered(
    intervals: Sequence[tuple[float, float]],
    start: float,
    end: float,
) -> bool:
    if end <= start:
        return False
    return any(
        item_start <= start + TIME_TOLERANCE and item_end >= end - TIME_TOLERANCE
        for item_start, item_end in intervals
    )


@dataclass
class RefinementConfig:
    """Bounded, documented parameters for evidence-supported boundary moves."""

    max_shift_before_seconds: float = 2.0
    max_shift_after_seconds: float = 2.0
    min_shift_seconds: float = 0.05
    audio_quiet_rms: float = 0.015
    visual_active_diff: float = 2.0
    min_support_signals: int = 1
    preferred_min_seconds: float | None = None
    preferred_max_seconds: float | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> RefinementConfig:
        """Build validated settings; unknown keys are ignored for caller convenience."""
        values = dict(data or {})
        try:
            config = cls(
                max_shift_before_seconds=float(
                    values.get("max_shift_before_seconds", cls.max_shift_before_seconds)
                ),
                max_shift_after_seconds=float(
                    values.get("max_shift_after_seconds", cls.max_shift_after_seconds)
                ),
                min_shift_seconds=float(values.get("min_shift_seconds", cls.min_shift_seconds)),
                audio_quiet_rms=float(values.get("audio_quiet_rms", cls.audio_quiet_rms)),
                visual_active_diff=float(values.get("visual_active_diff", cls.visual_active_diff)),
                min_support_signals=int(values.get("min_support_signals", cls.min_support_signals)),
                preferred_min_seconds=values.get("preferred_min_seconds"),
                preferred_max_seconds=values.get("preferred_max_seconds"),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid refinement configuration: {exc}") from exc
        return config.validated()

    def validated(self) -> RefinementConfig:
        """Raise ValueError when a parameter is unsafe."""
        for name, value in (
            ("max_shift_before_seconds", self.max_shift_before_seconds),
            ("max_shift_after_seconds", self.max_shift_after_seconds),
            ("min_shift_seconds", self.min_shift_seconds),
            ("audio_quiet_rms", self.audio_quiet_rms),
            ("visual_active_diff", self.visual_active_diff),
        ):
            if _finite_float(value, name) < 0:
                raise ValueError("refinement parameters cannot be negative")
        if self.visual_active_diff <= 0:
            raise ValueError("visual_active_diff must be positive")
        if isinstance(self.min_support_signals, bool) or not isinstance(self.min_support_signals, int):
            raise TypeError("min_support_signals must be an integer")
        if self.min_support_signals < 1:
            raise ValueError("min_support_signals must be at least one")
        if self.preferred_min_seconds is not None:
            self.preferred_min_seconds = _finite_float(
                self.preferred_min_seconds, "preferred_min_seconds"
            )
            if self.preferred_min_seconds < 0:
                raise ValueError("preferred_min_seconds cannot be negative")
        if self.preferred_max_seconds is not None:
            self.preferred_max_seconds = _finite_float(
                self.preferred_max_seconds, "preferred_max_seconds"
            )
            if self.preferred_max_seconds < 0:
                raise ValueError("preferred_max_seconds cannot be negative")
        if (
            self.preferred_min_seconds is not None
            and self.preferred_max_seconds is not None
            and self.preferred_max_seconds < self.preferred_min_seconds
        ):
            raise ValueError("preferred duration range is inverted")
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return a plain parameter document."""
        return {
            "max_shift_before_seconds": self.max_shift_before_seconds,
            "max_shift_after_seconds": self.max_shift_after_seconds,
            "min_shift_seconds": self.min_shift_seconds,
            "audio_quiet_rms": self.audio_quiet_rms,
            "visual_active_diff": self.visual_active_diff,
            "min_support_signals": self.min_support_signals,
            "preferred_min_seconds": self.preferred_min_seconds,
            "preferred_max_seconds": self.preferred_max_seconds,
        }


@dataclass
class BoundaryAdjustment:
    """One retained or applied boundary decision with its exact reason."""

    side: str
    original: float
    refined: float
    delta: float
    status: str
    reason: str
    support_score: int = 0
    event_ids: list[str] = field(default_factory=list)
    record_ids: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)

    def validate(self) -> BoundaryAdjustment:
        """Validate a boundary adjustment."""
        if self.side not in {"start", "end"}:
            raise ValueError("boundary side must be start or end")
        _finite_float(self.original, "adjustment.original")
        _finite_float(self.refined, "adjustment.refined")
        _finite_float(self.delta, "adjustment.delta")
        if self.status not in {"applied", "retained"}:
            raise ValueError("invalid adjustment status")
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("adjustment reason is required")
        for name in ("event_ids", "record_ids", "evidence"):
            value = getattr(self, name)
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"{name} must be a list of strings")
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable adjustment document."""
        return {
            "side": self.side,
            "original": self.original,
            "refined": self.refined,
            "delta": self.delta,
            "status": self.status,
            "reason": self.reason,
            "support_score": self.support_score,
            "event_ids": sorted(self.event_ids),
            "record_ids": sorted(self.record_ids),
            "evidence": sorted(self.evidence),
        }


@dataclass
class RefinedCandidate:
    """A separate refinement record; original candidate fields are never overwritten."""

    schema_version: int = REFINEMENT_SCHEMA_VERSION
    refinement_id: str = ""
    method: str = REFINEMENT_METHOD
    candidate_id: str = ""
    source_identity: dict[str, Any] = field(default_factory=dict)
    original_candidate: dict[str, Any] = field(default_factory=dict)
    original_start: float = 0.0
    original_end: float = 0.0
    original_duration: float = 0.0
    start: float = 0.0
    end: float = 0.0
    duration: float = 0.0
    source_duration: float | None = None
    boundary_adjustments: list[BoundaryAdjustment] = field(default_factory=list)
    supporting_evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    contextual_event_refs: list[dict[str, Any]] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    confidence: dict[str, Any] = field(default_factory=dict)
    uncertainty: dict[str, Any] = field(default_factory=dict)
    duration_info: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)

    def identity_payload(self) -> dict[str, Any]:
        """Return stable refinement inputs, excluding result and confidence fields."""
        record_ids = sorted(
            str(item.get("record_id", ""))
            for item in self.supporting_evidence_refs
            if isinstance(item, Mapping)
        )
        event_ids = sorted(
            str(item.get("event_id", ""))
            for item in self.contextual_event_refs
            if isinstance(item, Mapping)
        )
        return {
            "schema_version": self.schema_version,
            "method": self.method,
            "candidate_id": self.candidate_id,
            "source_hash": canonical_hash(self.source_identity),
            "original_start": _round_time(self.original_start),
            "original_end": _round_time(self.original_end),
            "start": _round_time(self.start),
            "end": _round_time(self.end),
            "parameters_hash": canonical_hash(self.parameters),
            "event_ids": event_ids,
            "record_ids": record_ids,
        }

    def compute_id(self) -> str:
        """Return the deterministic refinement identity."""
        return canonical_hash(self.identity_payload())

    def validate(self) -> RefinedCandidate:
        """Validate serialization, intervals, provenance and deterministic identity."""
        if self.schema_version != REFINEMENT_SCHEMA_VERSION or isinstance(self.schema_version, bool):
            raise ValueError("unsupported refinement schema version")
        if not isinstance(self.method, str) or not self.method:
            raise ValueError("method must be a non-empty string")
        if not isinstance(self.candidate_id, str) or not self.candidate_id:
            raise ValueError("candidate_id is required")
        if not isinstance(self.source_identity, dict) or not self.source_identity:
            raise ValueError("source_identity must be a non-empty object")
        original_start = _finite_float(self.original_start, "original_start")
        original_end = _finite_float(self.original_end, "original_end")
        start = _finite_float(self.start, "start")
        end = _finite_float(self.end, "end")
        if not (0 <= original_start < original_end):
            raise ValueError("original candidate interval is invalid")
        if not (0 <= start < end):
            raise ValueError("refined interval is invalid")
        if abs(_finite_float(self.original_duration, "original_duration") - (original_end - original_start)) > TIME_TOLERANCE:
            raise ValueError("original duration does not match original interval")
        if abs(_finite_float(self.duration, "duration") - (end - start)) > TIME_TOLERANCE:
            raise ValueError("refined duration does not match refined interval")
        if self.source_duration is not None:
            duration = _finite_float(self.source_duration, "source_duration")
            if duration <= 0 or end > duration + TIME_TOLERANCE:
                raise ValueError("refined interval exceeds source timeline bounds")
        if not isinstance(self.original_candidate, Mapping):
            raise TypeError("original_candidate must be an object")
        if (
            _finite_float(self.original_candidate.get("start"), "original_candidate.start") != original_start
            or _finite_float(self.original_candidate.get("end"), "original_candidate.end") != original_end
        ):
            raise ValueError("original_candidate timestamps do not match the preserved original")
        if len(self.boundary_adjustments) != 2:
            raise ValueError("exactly two boundary adjustments are required")
        if {item.side for item in self.boundary_adjustments} != {"start", "end"}:
            raise ValueError("boundary adjustments must cover start and end")
        for adjustment in self.boundary_adjustments:
            adjustment.validate()
        for name in (
            "supporting_evidence_refs",
            "contextual_event_refs",
            "diagnostics",
        ):
            value = getattr(self, name)
            if not isinstance(value, list) or any(not isinstance(item, dict if name != "diagnostics" else str) for item in value):
                raise ValueError(f"{name} has an invalid shape")
        for name in (
            "coverage",
            "confidence",
            "uncertainty",
            "duration_info",
            "validation",
            "provenance",
            "parameters",
        ):
            if not isinstance(getattr(self, name), dict):
                raise TypeError(f"{name} must be an object")
        if self.confidence.get("level") not in VALID_CONFIDENCE_LEVELS:
            raise ValueError("invalid confidence level")
        if self.validation.get("status") not in VALID_VALIDATION_STATUSES:
            raise ValueError("invalid validation status")
        for name, value in (
            ("source_identity", self.source_identity),
            ("original_candidate", self.original_candidate),
            ("supporting_evidence_refs", self.supporting_evidence_refs),
            ("contextual_event_refs", self.contextual_event_refs),
            ("coverage", self.coverage),
            ("confidence", self.confidence),
            ("uncertainty", self.uncertainty),
            ("duration_info", self.duration_info),
            ("validation", self.validation),
            ("provenance", self.provenance),
            ("diagnostics", self.diagnostics),
            ("parameters", self.parameters),
        ):
            try:
                canonical_hash(value)
            except CheckpointError as exc:
                raise ValueError(f"{name} is not serializable: {exc}") from exc
        expected_id = self.compute_id()
        if not self.refinement_id:
            self.refinement_id = expected_id
        elif self.refinement_id != expected_id:
            raise ValueError("refinement_id does not match refinement identity")
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return a fully serializable refinement document."""
        return {
            "schema_version": self.schema_version,
            "refinement_id": self.refinement_id,
            "method": self.method,
            "candidate_id": self.candidate_id,
            "source_identity": dict(self.source_identity),
            "original_candidate": copy.deepcopy(dict(self.original_candidate)),
            "original_start": self.original_start,
            "original_end": self.original_end,
            "original_duration": self.original_duration,
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "source_duration": self.source_duration,
            "boundary_adjustments": [item.to_dict() for item in self.boundary_adjustments],
            "supporting_evidence_refs": [copy.deepcopy(dict(item)) for item in self.supporting_evidence_refs],
            "contextual_event_refs": [copy.deepcopy(dict(item)) for item in self.contextual_event_refs],
            "coverage": dict(self.coverage),
            "confidence": dict(self.confidence),
            "uncertainty": dict(self.uncertainty),
            "duration_info": dict(self.duration_info),
            "validation": dict(self.validation),
            "provenance": dict(self.provenance),
            "diagnostics": list(self.diagnostics),
            "parameters": dict(self.parameters),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RefinedCandidate:
        """Rebuild and validate a refinement document."""
        try:
            record = cls(
                schema_version=int(data["schema_version"]),
                refinement_id=str(data.get("refinement_id", "")),
                method=str(data["method"]),
                candidate_id=str(data["candidate_id"]),
                source_identity=dict(data["source_identity"]),
                original_candidate=dict(data["original_candidate"]),
                original_start=float(data["original_start"]),
                original_end=float(data["original_end"]),
                original_duration=float(data["original_duration"]),
                start=float(data["start"]),
                end=float(data["end"]),
                duration=float(data["duration"]),
                source_duration=data.get("source_duration"),
                boundary_adjustments=[
                    BoundaryAdjustment(
                        side=str(item["side"]),
                        original=float(item["original"]),
                        refined=float(item["refined"]),
                        delta=float(item["delta"]),
                        status=str(item["status"]),
                        reason=str(item["reason"]),
                        support_score=int(item.get("support_score", 0)),
                        event_ids=[str(value) for value in item.get("event_ids", [])],
                        record_ids=[str(value) for value in item.get("record_ids", [])],
                        evidence=[str(value) for value in item.get("evidence", [])],
                    )
                    for item in data["boundary_adjustments"]
                ],
                supporting_evidence_refs=[dict(item) for item in data.get("supporting_evidence_refs", [])],
                contextual_event_refs=[dict(item) for item in data.get("contextual_event_refs", [])],
                coverage=dict(data.get("coverage", {})),
                confidence=dict(data.get("confidence", {})),
                uncertainty=dict(data.get("uncertainty", {})),
                duration_info=dict(data.get("duration_info", {})),
                validation=dict(data.get("validation", {})),
                provenance=dict(data.get("provenance", {})),
                diagnostics=[str(item) for item in data.get("diagnostics", [])],
                parameters=dict(data.get("parameters", {})),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid refinement record: {exc}") from exc
        return record.validate()


@dataclass
class RefinementResult:
    """Deterministic Stage 6 outcome retaining every evaluated candidate."""

    candidates: list[RefinedCandidate] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)
    evaluated_count: int = 0
    changed_count: int = 0
    unchanged_count: int = 0
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Return a fully serializable refinement result."""
        return {
            "method": REFINEMENT_METHOD,
            "candidates": [item.to_dict() for item in self.candidates],
            "diagnostics": sorted(self.diagnostics),
            "parameters": dict(self.parameters),
            "evaluated_count": self.evaluated_count,
            "changed_count": self.changed_count,
            "unchanged_count": self.unchanged_count,
            "cancelled": self.cancelled,
        }


@dataclass(frozen=True)
class _ObservationRef:
    event_id: str
    observation_id: str
    signal: str
    evidence_type: str
    record_id: str
    chunk_id: str
    start: float
    end: float
    strength: float | None
    record_status: str

    @property
    def positive(self) -> bool:
        return self.record_status in POSITIVE_RECORD_STATUSES


@dataclass(frozen=True)
class _MeasureWindow:
    record_id: str
    evidence_type: str
    chunk_id: str
    start: float
    end: float
    value: float
    threshold: float

    @property
    def quiet(self) -> bool:
        return self.evidence_type == "audio" and self.value <= self.threshold

    @property
    def active_visual(self) -> bool:
        return self.evidence_type == "visual" and self.value >= self.threshold


@dataclass(frozen=True)
class _Proposal:
    side: str
    time: float
    support_score: int
    reason: str
    kind: str
    event_ids: tuple[str, ...] = ()
    record_ids: tuple[str, ...] = ()
    signals: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()


@dataclass
class _ContextIndex:
    events: dict[str, ContextEvent] = field(default_factory=dict)
    records: dict[str, EvidenceRecord] = field(default_factory=dict)
    observations: dict[str, list[_ObservationRef]] = field(default_factory=dict)
    audio_windows: list[_MeasureWindow] = field(default_factory=list)
    visual_windows: list[_MeasureWindow] = field(default_factory=list)
    audio_starts: list[float] = field(default_factory=list)
    visual_starts: list[float] = field(default_factory=list)


def _coerce_events(values: Any, diagnostics: list[str]) -> list[ContextEvent]:
    if values is None:
        return []
    if isinstance(values, ContextEvent):
        items: list[Any] = [values]
    elif isinstance(values, Mapping):
        items = [values]
    elif isinstance(values, Iterable) and not isinstance(values, (str, bytes)):
        items = list(values)
    else:
        diagnostics.append("ignored events input with an unsupported type")
        return []
    result: list[ContextEvent] = []
    for index, value in enumerate(items):
        try:
            event = value if isinstance(value, ContextEvent) else ContextEvent.from_dict(value)
            result.append(event.validate())
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid event at index {index}: {str(exc)[:500]}")
    return result


def _coerce_records(values: Any, diagnostics: list[str]) -> list[EvidenceRecord]:
    if values is None:
        return []
    if isinstance(values, EvidenceRecord):
        items: list[Any] = [values]
    elif isinstance(values, Mapping):
        items = [values]
    elif isinstance(values, Iterable) and not isinstance(values, (str, bytes)):
        items = list(values)
    else:
        diagnostics.append("ignored evidence input with an unsupported type")
        return []
    result: list[EvidenceRecord] = []
    for index, value in enumerate(items):
        try:
            record = value if isinstance(value, EvidenceRecord) else EvidenceRecord.from_dict(value)
            result.append(record.validate())
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid evidence record at index {index}: {str(exc)[:500]}")
    return result


def _coerce_candidates(
    value: Any,
    diagnostics: list[str],
) -> tuple[list[ClipCandidate], dict[str, Any]]:
    parameters: dict[str, Any] = {}
    if isinstance(value, CandidateRankingResult):
        source: Any = value.candidates
        parameters = dict(value.parameters)
    elif isinstance(value, Mapping) and "candidates" in value:
        source = value["candidates"]
        raw_parameters = value.get("parameters", {})
        parameters = dict(raw_parameters) if isinstance(raw_parameters, Mapping) else {}
    elif isinstance(value, (Mapping, ClipCandidate)):
        source = [value]
    elif isinstance(value, Iterable) and not isinstance(value, (str, bytes)):
        source = list(value)
    else:
        raise ValueError("candidates must be ranked candidates or a ranking result")
    result: list[ClipCandidate] = []
    for index, item in enumerate(source):
        try:
            result.append(copy.deepcopy(coerce_candidate(item)))
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid candidate at index {index}: {str(exc)[:500]}")
    return result, parameters


def _build_context_index(
    events: Sequence[ContextEvent],
    records: Sequence[EvidenceRecord],
    settings: RefinementConfig,
) -> _ContextIndex:
    index = _ContextIndex()
    for event in events:
        index.events[event.event_id] = event
        observations: list[_ObservationRef] = []
        for raw in event.observations:
            if not isinstance(raw, Mapping):
                continue
            try:
                start = _finite_float(raw.get("start"), "observation.start")
                end = _finite_float(raw.get("end"), "observation.end")
            except (TypeError, ValueError):
                continue
            record_id = str(raw.get("record_id", ""))
            record_status = str(raw.get("record_status", ""))
            if not record_status and record_id in {item.record_id for item in records}:
                record_status = next(item.status for item in records if item.record_id == record_id)
            strength = raw.get("strength")
            if strength is not None:
                try:
                    strength = _finite_float(strength, "observation.strength")
                except (TypeError, ValueError):
                    strength = None
            observations.append(
                _ObservationRef(
                    event_id=event.event_id,
                    observation_id=str(raw.get("observation_id", "")),
                    signal=str(raw.get("signal", "")),
                    evidence_type=str(raw.get("evidence_type", "")),
                    record_id=record_id,
                    chunk_id=str(raw.get("chunk_id", "")),
                    start=start,
                    end=end,
                    strength=strength,
                    record_status=record_status,
                )
            )
        index.observations[event.event_id] = sorted(
            observations,
            key=lambda item: (item.start, item.end, item.signal, item.observation_id),
        )

    record_ids = {item.record_id for item in records}
    for record in records:
        index.records[record.record_id] = record
        if record.status not in POSITIVE_RECORD_STATUSES:
            continue
        measurements = record.measurements if isinstance(record.measurements, Mapping) else {}
        if record.evidence_type == "audio":
            raw_windows = measurements.get("windows", [])
            threshold = _safe_float(record.parameters.get("quiet_threshold"), settings.audio_quiet_rms)
        elif record.evidence_type == "visual":
            raw_windows = measurements.get("sampled_frames", [])
            threshold = _safe_float(record.parameters.get("active_threshold"), settings.visual_active_diff)
        else:
            continue
        if not isinstance(raw_windows, list):
            continue
        windows: list[_MeasureWindow] = []
        for raw in raw_windows:
            if not isinstance(raw, Mapping):
                continue
            try:
                start = _finite_float(raw.get("start"), "window.start")
                end = _finite_float(raw.get("end"), "window.end")
                value = _finite_float(
                    raw.get("rms") if record.evidence_type == "audio" else raw.get("mean_abs_diff"),
                    "window.value",
                )
            except (TypeError, ValueError):
                continue
            if end > start:
                windows.append(
                    _MeasureWindow(
                        record_id=record.record_id,
                        evidence_type=record.evidence_type,
                        chunk_id=record.chunk_id,
                        start=start,
                        end=end,
                        value=value,
                        threshold=threshold,
                    )
                )
        windows.sort(key=lambda item: (item.start, item.end, item.record_id))
        if record.evidence_type == "audio":
            index.audio_windows.extend(windows)
        else:
            index.visual_windows.extend(windows)
    index.audio_windows.sort(key=lambda item: (item.start, item.end, item.record_id))
    index.visual_windows.sort(key=lambda item: (item.start, item.end, item.record_id))
    index.audio_starts = [item.start for item in index.audio_windows]
    index.visual_starts = [item.start for item in index.visual_windows]
    del record_ids
    return index


def _safe_float(value: Any, default: float) -> float:
    try:
        return _finite_float(value, "measurement")
    except (TypeError, ValueError):
        return default


def _region(event: ContextEvent, name: str) -> dict[str, Any]:
    structure = event.structure if isinstance(event.structure, Mapping) else {}
    value = structure.get(name)
    return dict(value) if isinstance(value, Mapping) else {}


def _relevant_events(
    candidate: ClipCandidate,
    index: _ContextIndex,
    diagnostics: list[str],
) -> list[ContextEvent]:
    events: list[ContextEvent] = []
    for event_id in sorted(candidate.event_ids):
        event = index.events.get(event_id)
        if event is None:
            diagnostics.append(f"{candidate.candidate_id}: referenced event {event_id} was not supplied")
            continue
        events.append(event)
    return events


def _coverage_facts(
    candidate: ClipCandidate,
    events: Sequence[ContextEvent],
    records: Sequence[EvidenceRecord],
    source_duration: float | None,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], dict[str, Any]]:
    verified: list[tuple[float, float]] = []
    gaps: list[tuple[float, float]] = []
    failed: set[str] = set()
    missing: set[str] = set()
    statuses: list[str] = []
    for event in events:
        coverage = event.coverage if isinstance(event.coverage, Mapping) else {}
        verified.extend(_intervals_from(coverage.get("verified_intervals", []), "verified_interval"))
        gaps.extend(_intervals_from(coverage.get("gaps", []), "coverage_gap"))
        statuses.append(str(coverage.get("status", "unknown")))
        for key, bucket in (("failed_chunks", failed), ("missing_chunks", missing)):
            values = coverage.get(key, [])
            if isinstance(values, list):
                bucket.update(str(item) for item in values)
    for item in candidate.evidence_refs:
        record = None
        record_id = str(item.get("record_id", ""))
        for candidate_record in records:
            if candidate_record.record_id == record_id:
                record = candidate_record
                break
        if record is None:
            continue
        if record.status in POSITIVE_RECORD_STATUSES:
            verified.append((record.core_start, record.core_end))
        elif record.status == "failed":
            failed.add(record.chunk_id)
        else:
            missing.add(record.chunk_id)
    verified = _merge_intervals(verified)
    gaps = _merge_intervals(gaps)
    if source_duration is not None:
        gaps = _merge_intervals([*gaps, *_subtract_intervals([(0.0, source_duration)], verified)])
    gap_in_window = _intersects(gaps, [(candidate.start, candidate.end)])
    covered = _segment_covered(verified, candidate.start, candidate.end)
    if "incomplete" in statuses or failed or missing or gap_in_window:
        status = "incomplete"
    elif statuses and all(item == "verified" for item in statuses) and covered:
        status = "verified"
    elif statuses or verified:
        status = "unknown"
    else:
        status = "unavailable"
    facts = {
        "status": status,
        "verified_intervals": [
            {"start": _round_time(start), "end": _round_time(end)} for start, end in verified
        ],
        "gaps": [{"start": _round_time(start), "end": _round_time(end)} for start, end in gaps],
        "failed_chunks": sorted(failed),
        "missing_chunks": sorted(missing),
        "candidate_covered": covered,
        "basis": "stage2_verified_intervals_and_stage3_records",
    }
    return verified, gaps, facts


def _windows_in_range(
    windows: Sequence[_MeasureWindow],
    starts: Sequence[float],
    start: float,
    end: float,
) -> list[_MeasureWindow]:
    index = bisect.bisect_left(starts, start - TIME_TOLERANCE)
    result: list[_MeasureWindow] = []
    while index < len(windows) and windows[index].start <= end + TIME_TOLERANCE:
        if windows[index].end >= start - TIME_TOLERANCE:
            result.append(windows[index])
        index += 1
    return result


def _start_proposals(
    candidate: ClipCandidate,
    events: Sequence[ContextEvent],
    index: _ContextIndex,
    settings: RefinementConfig,
) -> list[_Proposal]:
    limit = candidate.start - settings.max_shift_before_seconds
    proposals: list[_Proposal] = []
    for event in events:
        if event.status == "incomplete":
            continue
        positive_observations = [
            item for item in index.observations.get(event.event_id, []) if item.positive
        ]
        if not positive_observations:
            continue
        event_signals = tuple(sorted({item.signal for item in positive_observations}))
        event_record_ids = tuple(sorted({item.record_id for item in positive_observations}))
        core_status = str(_region(event, "core").get("status", "unavailable"))
        event_score = 2 if core_status == "supported" else 1
        if limit <= event.start <= candidate.start - settings.min_shift_seconds:
            proposals.append(
                _Proposal(
                    side="start",
                    time=_round_time(event.start),
                    support_score=event_score,
                    reason=(
                        "contextual event beginning immediately before the candidate"
                        if core_status == "supported"
                        else "uncertain contextual event beginning before the candidate"
                    ),
                    kind="event_boundary",
                    event_ids=(event.event_id,),
                    record_ids=event_record_ids,
                    signals=event_signals,
                    evidence=[f"event:{event.event_id}"],
                )
            )
        buildup = _region(event, "buildup")
        buildup_start = _safe_float(buildup.get("start"), event.start)
        buildup_status = str(buildup.get("status", "unavailable"))
        buildup_observations = [
            item
            for item in index.observations.get(event.event_id, [])
            if item.positive
            and item.start >= buildup_start - TIME_TOLERANCE
            and item.end <= event.start + TIME_TOLERANCE
        ]
        buildup_signals = tuple(
            sorted(
                set(buildup.get("signals", [])) | {item.signal for item in buildup_observations}
            )
        )
        if limit <= buildup_start <= candidate.start - settings.min_shift_seconds:
            if buildup_status == "supported":
                proposals.append(
                    _Proposal(
                        side="start",
                        time=_round_time(buildup_start),
                        support_score=3,
                        reason="supported buildup region preserved as necessary lead-in",
                        kind="buildup",
                        event_ids=(event.event_id,),
                        record_ids=tuple(buildup.get("evidence_refs", [])),
                        signals=buildup_signals,
                        evidence=[f"event:{event.event_id}:buildup"],
                    )
                )
            elif buildup_status == "uncertain" and buildup_observations:
                proposals.append(
                    _Proposal(
                        side="start",
                        time=_round_time(buildup_start),
                        support_score=1,
                        reason="uncertain buildup retained because positive observations corroborate it",
                        kind="buildup",
                        event_ids=(event.event_id,),
                        record_ids=tuple(item.record_id for item in buildup_observations),
                        signals=buildup_signals,
                        evidence=[f"event:{event.event_id}:buildup"],
                    )
                )
        for observation in index.observations.get(event.event_id, []):
            if not observation.positive:
                continue
            if not (limit <= observation.start <= candidate.start - settings.min_shift_seconds):
                continue
            if observation.signal in PRIMARY_SIGNALS:
                score = 2
                reason = "primary onset observation inside the contextual event"
            elif observation.signal in SUPPORT_SIGNALS and buildup_status in {"supported", "uncertain"}:
                score = 1
                reason = "support activity inside the event buildup region"
            else:
                continue
            proposals.append(
                _Proposal(
                    side="start",
                    time=_round_time(observation.start),
                    support_score=score,
                    reason=reason,
                    kind="observation",
                    event_ids=(event.event_id,),
                    record_ids=(observation.record_id,),
                    signals=(observation.signal,),
                    evidence=[f"observation:{observation.observation_id}"],
                )
            )
    primary_starts = [
        item.start
        for event in events
        for item in index.observations.get(event.event_id, [])
        if item.positive and item.signal in PRIMARY_SIGNALS
    ]
    for window in _windows_in_range(
        index.audio_windows,
        index.audio_starts,
        limit,
        candidate.start + TIME_TOLERANCE,
    ):
        if not window.quiet or window.end > candidate.start + TIME_TOLERANCE:
            continue
        corroborated = any(
            window.end - TIME_TOLERANCE <= value <= candidate.start + TIME_TOLERANCE
            for value in [*[event.start for event in events], *primary_starts]
        )
        if not corroborated:
            continue
        proposals.append(
            _Proposal(
                side="start",
                time=_round_time(window.end),
                support_score=2,
                reason="analyzed audio pause immediately before event onset",
                kind="audio_pause",
                record_ids=(window.record_id,),
                signals=("audio_activity",),
                evidence=[f"record:{window.record_id}:window={_round_time(window.start)}"],
            )
        )
    for window in _windows_in_range(
        index.visual_windows,
        index.visual_starts,
        limit,
        candidate.start + TIME_TOLERANCE,
    ):
        if not window.active_visual or window.end > candidate.start + TIME_TOLERANCE:
            continue
        corroborated = any(
            window.start - TIME_TOLERANCE <= value <= candidate.start + TIME_TOLERANCE
            for value in [*[event.start for event in events], *primary_starts]
        )
        if not corroborated:
            continue
        proposals.append(
            _Proposal(
                side="start",
                time=_round_time(window.start),
                support_score=2,
                reason="analyzed visual transition immediately before event onset",
                kind="visual_transition",
                record_ids=(window.record_id,),
                signals=("visual_change",),
                evidence=[f"record:{window.record_id}:window={_round_time(window.start)}"],
            )
        )
    return proposals


def _end_proposals(
    candidate: ClipCandidate,
    events: Sequence[ContextEvent],
    index: _ContextIndex,
    settings: RefinementConfig,
) -> list[_Proposal]:
    limit = candidate.end + settings.max_shift_after_seconds
    proposals: list[_Proposal] = []
    for event in events:
        if event.status == "incomplete":
            continue
        positive_observations = [
            item for item in index.observations.get(event.event_id, []) if item.positive
        ]
        if not positive_observations:
            continue
        event_signals = tuple(sorted({item.signal for item in positive_observations}))
        event_record_ids = tuple(sorted({item.record_id for item in positive_observations}))
        core_status = str(_region(event, "core").get("status", "unavailable"))
        event_score = 2 if core_status == "supported" else 1
        if candidate.end + settings.min_shift_seconds <= event.end <= limit:
            aftermath = _region(event, "aftermath")
            supported_aftermath = str(aftermath.get("status", "unavailable")) == "supported"
            proposals.append(
                _Proposal(
                    side="end",
                    time=_round_time(event.end),
                    support_score=max(event_score, 2) if supported_aftermath else event_score,
                    reason=(
                        "supported aftermath preserved through contextual event completion"
                        if supported_aftermath
                        else "contextual event completion retained"
                    ),
                    kind="event_boundary",
                    event_ids=(event.event_id,),
                    record_ids=event_record_ids,
                    signals=event_signals,
                    evidence=[f"event:{event.event_id}"],
                )
            )
        aftermath = _region(event, "aftermath")
        aftermath_end = _safe_float(aftermath.get("end"), event.end)
        aftermath_status = str(aftermath.get("status", "unavailable"))
        aftermath_observations = [
            item
            for item in index.observations.get(event.event_id, [])
            if item.positive
            and item.end >= aftermath_end - TIME_TOLERANCE
            and item.start >= event.end - settings.max_shift_after_seconds - TIME_TOLERANCE
        ]
        aftermath_signals = tuple(
            sorted(
                set(aftermath.get("signals", [])) | {item.signal for item in aftermath_observations}
            )
        )
        if candidate.end + settings.min_shift_seconds <= aftermath_end <= limit:
            if aftermath_status == "supported":
                proposals.append(
                    _Proposal(
                        side="end",
                        time=_round_time(aftermath_end),
                        support_score=3,
                        reason="supported aftermath region preserved through completion",
                        kind="aftermath",
                        event_ids=(event.event_id,),
                        record_ids=tuple(aftermath.get("evidence_refs", [])),
                        signals=aftermath_signals,
                        evidence=[f"event:{event.event_id}:aftermath"],
                    )
                )
            elif aftermath_status == "uncertain" and aftermath_observations:
                proposals.append(
                    _Proposal(
                        side="end",
                        time=_round_time(aftermath_end),
                        support_score=1,
                        reason="uncertain aftermath retained because positive observations corroborate it",
                        kind="aftermath",
                        event_ids=(event.event_id,),
                        record_ids=tuple(item.record_id for item in aftermath_observations),
                        signals=aftermath_signals,
                        evidence=[f"event:{event.event_id}:aftermath"],
                    )
                )
        for observation in index.observations.get(event.event_id, []):
            if not observation.positive:
                continue
            if not (candidate.end + settings.min_shift_seconds <= observation.end <= limit):
                continue
            if observation.signal in PRIMARY_SIGNALS:
                score = 2
                reason = "primary completion observation inside the contextual event"
            elif observation.signal in SUPPORT_SIGNALS and aftermath_status in {"supported", "uncertain"}:
                score = 1
                reason = "support activity inside the event aftermath region"
            else:
                continue
            proposals.append(
                _Proposal(
                    side="end",
                    time=_round_time(observation.end),
                    support_score=score,
                    reason=reason,
                    kind="observation",
                    event_ids=(event.event_id,),
                    record_ids=(observation.record_id,),
                    signals=(observation.signal,),
                    evidence=[f"observation:{observation.observation_id}"],
                )
            )
    primary_ends = [
        item.end
        for event in events
        for item in index.observations.get(event.event_id, [])
        if item.positive and item.signal in PRIMARY_SIGNALS
    ]
    for window in _windows_in_range(
        index.audio_windows,
        index.audio_starts,
        candidate.end - TIME_TOLERANCE,
        limit,
    ):
        if not window.quiet or window.start < candidate.end - TIME_TOLERANCE:
            continue
        corroborated = any(
            value <= window.start + TIME_TOLERANCE
            and value >= candidate.end - settings.max_shift_after_seconds - TIME_TOLERANCE
            for value in [*primary_ends, *[event.end for event in events]]
        )
        if not corroborated:
            continue
        proposals.append(
            _Proposal(
                side="end",
                time=_round_time(window.start),
                support_score=2,
                reason="analyzed audio pause after completed activity",
                kind="audio_pause",
                record_ids=(window.record_id,),
                signals=("audio_activity",),
                evidence=[f"record:{window.record_id}:window={_round_time(window.start)}"],
            )
        )
    for window in _windows_in_range(
        index.visual_windows,
        index.visual_starts,
        candidate.end - TIME_TOLERANCE,
        limit,
    ):
        if not window.active_visual or window.start < candidate.end - TIME_TOLERANCE:
            continue
        corroborated = any(
            value - TIME_TOLERANCE <= window.end <= limit + TIME_TOLERANCE
            for value in [*primary_ends, *[event.end for event in events]]
        )
        if not corroborated:
            continue
        proposals.append(
            _Proposal(
                side="end",
                time=_round_time(window.end),
                support_score=2,
                reason="analyzed visual transition after event completion",
                kind="visual_transition",
                record_ids=(window.record_id,),
                signals=("visual_change",),
                evidence=[f"record:{window.record_id}:window={_round_time(window.start)}"],
            )
        )
    return proposals


def _duration_violation(
    start: float,
    end: float,
    settings: RefinementConfig,
) -> float:
    low = settings.preferred_min_seconds
    high = settings.preferred_max_seconds
    if low is None and high is None:
        return 0.0
    duration = end - start
    if low is not None and duration < low:
        return low - duration
    if high is not None and duration > high:
        return duration - high
    return 0.0


def _choose_proposal(
    candidate: ClipCandidate,
    proposals: Sequence[_Proposal],
    side: str,
    verified: Sequence[tuple[float, float]],
    gaps: Sequence[tuple[float, float]],
    other_start: float,
    other_end: float,
    source_duration: float | None,
    settings: RefinementConfig,
    diagnostics: list[str],
) -> _Proposal | None:
    usable: list[_Proposal] = []
    for proposal in proposals:
        if side == "start" and source_duration is not None and proposal.time < -TIME_TOLERANCE:
            continue
        if side == "end" and source_duration is not None and proposal.time > source_duration + TIME_TOLERANCE:
            continue
        if len(set(proposal.signals)) < settings.min_support_signals:
            diagnostics.append(
                f"{candidate.candidate_id}: kept {side} boundary; "
                f"proposal had fewer than {settings.min_support_signals} corroborating signal(s)"
            )
            continue
        if side == "start":
            if not _segment_covered(verified, proposal.time, candidate.start):
                continue
            if _intersects(gaps, [(proposal.time, candidate.start)]):
                continue
            start, end = proposal.time, other_end
        else:
            if not _segment_covered(verified, candidate.end, proposal.time):
                continue
            if _intersects(gaps, [(candidate.end, proposal.time)]):
                continue
            start, end = other_start, proposal.time
        original_violation = _duration_violation(candidate.start, candidate.end, settings)
        new_violation = _duration_violation(start, end, settings)
        if proposal.support_score < 2 and new_violation > original_violation + TIME_TOLERANCE:
            diagnostics.append(
                f"{candidate.candidate_id}: kept {side} boundary; weak evidence would worsen duration preference"
            )
            continue
        usable.append(proposal)
    if not usable:
        return None
    if side == "start":
        usable.sort(key=lambda item: (-item.support_score, item.time, item.kind, item.reason, item.evidence))
    else:
        usable.sort(key=lambda item: (-item.support_score, -item.time, item.kind, item.reason, item.evidence))
    return usable[0]


def _duration_info(
    original_duration: float,
    final_duration: float,
    settings: RefinementConfig,
    start_proposal: _Proposal | None,
    end_proposal: _Proposal | None,
) -> dict[str, Any]:
    low = settings.preferred_min_seconds
    high = settings.preferred_max_seconds
    reasons: list[str] = []
    if low is None and high is None:
        status = "not_configured"
        reasons.append("no preferred duration range was configured")
    elif final_duration < (low or 0.0):
        status = "shorter_than_preferred"
        reasons.append(f"final duration {final_duration:.6f}s is below preferred minimum")
    elif high is not None and final_duration > high:
        status = "longer_than_preferred"
        reasons.append(f"final duration {final_duration:.6f}s exceeds preferred maximum")
    else:
        status = "within_preference"
        reasons.append("final duration lies inside the configured preference")
    if low is not None or high is not None:
        if (start_proposal is not None and start_proposal.support_score < 2) or (
            end_proposal is not None and end_proposal.support_score < 2
        ):
            reasons.append("duration preference prevented weak-evidence extensions")
        if status in {"shorter_than_preferred", "longer_than_preferred"}:
            reasons.append("context was preserved instead of silently truncating the event")
    return {
        "status": status,
        "original_duration": _round_time(original_duration),
        "final_duration": _round_time(final_duration),
        "preferred_min_seconds": low,
        "preferred_max_seconds": high,
        "reasons": reasons,
        "meaning": "caller preference only; never a semantic or quality judgement",
    }


def _confidence(
    coverage_facts: Mapping[str, Any],
    events: Sequence[ContextEvent],
    used: Sequence[_Proposal],
    positive_records: Sequence[str],
    missing_event_count: int,
) -> dict[str, Any]:
    signals = sorted({signal for proposal in used for signal in proposal.signals})
    coverage_component = {
        "verified": 1.0,
        "unknown": 0.4,
        "incomplete": 0.25,
        "unavailable": 0.0,
    }.get(str(coverage_facts.get("status", "unavailable")), 0.0)
    modality_component = 0.0 if not positive_records else (0.25 if len(signals) > 1 else 0.15)
    structure_statuses = [
        str(_region(event, "core").get("status", "unavailable")) for event in events
    ]
    structure_component = 1.0 if "supported" in structure_statuses else (0.5 if "uncertain" in structure_statuses else 0.0)
    value = _clamp(0.5 * coverage_component + 0.25 * modality_component + 0.25 * structure_component)
    reasons = [
        f"coverage_status={coverage_facts.get('status')}",
        f"positive_record_count={len(positive_records)}",
        f"signals={','.join(signals) if signals else 'none'}",
        f"structure_status={max(structure_statuses, key=lambda item: {'supported': 2, 'uncertain': 1}.get(item, 0)) if structure_statuses else 'none'}",
    ]
    if missing_event_count:
        reasons.append(f"{missing_event_count} referenced event(s) were unavailable")
    if coverage_facts.get("failed_chunks") or coverage_facts.get("missing_chunks"):
        reasons.append("failed or missing chunks were not treated as inactivity")
    if not used:
        level = "none"
    elif value >= 0.75 and coverage_facts.get("status") == "verified":
        level = "high"
    elif value >= 0.45:
        level = "medium"
    else:
        level = "low"
    return {
        "level": level,
        "value": _round_time(value),
        "basis": "measured_coverage_and_modality_plus_heuristic_structure_prior",
        "signals": signals,
        "reasons": reasons,
        "meaning": "evidence support and coverage only; not semantic confidence or editing quality",
    }


def _uncertainty(
    confidence: Mapping[str, Any],
    coverage_facts: Mapping[str, Any],
    diagnostics: Sequence[str],
    duration_info: Mapping[str, Any],
) -> dict[str, Any]:
    inverse = {"high": "low", "medium": "medium", "low": "high", "none": "high"}
    reasons: list[str] = []
    if confidence.get("level") != "high":
        reasons.append("evidence support did not reach high confidence")
    if coverage_facts.get("status") != "verified":
        reasons.append("supporting timeline coverage was not fully verified")
    if coverage_facts.get("gaps"):
        reasons.append("verified-coverage gaps were respected and not treated as silence")
    if duration_info.get("status") in {"shorter_than_preferred", "longer_than_preferred"}:
        reasons.append("preferred duration could not be satisfied without harming context")
    for message in diagnostics:
        if "not supplied" in message or "degraded" in message or "not treated as positive" in message:
            reasons.append(message)
    return {
        "level": inverse.get(str(confidence.get("level")), "high"),
        "reasons": reasons,
        "meaning": "explicit limits of this refinement; missing evidence is never proof of inactivity",
    }


def _evidence_refs(
    candidate: ClipCandidate,
    events: Sequence[ContextEvent],
    records: Sequence[EvidenceRecord],
    used: Sequence[_Proposal],
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for item in candidate.evidence_refs:
        record_id = str(item.get("record_id", ""))
        if not record_id:
            continue
        status = str(item.get("status", ""))
        if not status:
            status = next((record.status for record in records if record.record_id == record_id), "unknown")
        by_id[record_id] = {
            "record_id": record_id,
            "evidence_type": str(item.get("evidence_type", "")),
            "chunk_id": str(item.get("chunk_id", "")),
            "status": status,
            "positive": status in POSITIVE_RECORD_STATUSES,
            "roles": set(),
        }
    for event in events:
        for item in event.evidence_refs:
            record_id = str(item.get("record_id", ""))
            if not record_id or record_id in by_id:
                continue
            status = str(item.get("status", "unknown"))
            by_id[record_id] = {
                "record_id": record_id,
                "evidence_type": str(item.get("evidence_type", "")),
                "chunk_id": str(item.get("chunk_id", "")),
                "status": status,
                "positive": status in POSITIVE_RECORD_STATUSES,
                "roles": set(),
            }
    for proposal in used:
        for record_id in proposal.record_ids:
            if record_id in by_id:
                by_id[record_id]["roles"].add(proposal.side)
    result: list[dict[str, Any]] = []
    for record_id in sorted(by_id):
        item = dict(by_id[record_id])
        item["roles"] = sorted(item.pop("roles"))
        result.append(item)
    return result


def _event_refs(
    events: Sequence[ContextEvent],
    used: Sequence[_Proposal],
) -> list[dict[str, Any]]:
    roles: dict[str, set[str]] = {event.event_id: {"candidate_event"} for event in events}
    for proposal in used:
        for event_id in proposal.event_ids:
            roles.setdefault(event_id, set()).add(proposal.kind)
    result: list[dict[str, Any]] = []
    for event in sorted(events, key=lambda item: (item.start, item.end, item.event_id)):
        coverage = event.coverage if isinstance(event.coverage, Mapping) else {}
        result.append(
            {
                "event_id": event.event_id,
                "start": _round_time(event.start),
                "end": _round_time(event.end),
                "event_status": event.status,
                "coverage_status": str(coverage.get("status", "unknown")),
                "chunk_ids": sorted(str(item) for item in event.chunk_ids),
                "roles": sorted(roles.get(event.event_id, {"candidate_event"})),
            }
        )
    return result


def _refine_one(
    candidate: ClipCandidate,
    index: _ContextIndex,
    settings: RefinementConfig,
    source_duration: float | None,
    diagnostics: list[str],
) -> RefinedCandidate:
    events = _relevant_events(candidate, index, diagnostics)
    record_ids = sorted(
        {
            str(item.get("record_id", ""))
            for item in candidate.evidence_refs
            if str(item.get("record_id", "")) in index.records
        }
    )
    records = [index.records[record_id] for record_id in record_ids]
    verified, gaps, coverage_facts = _coverage_facts(candidate, events, records, source_duration)
    start_proposals = _start_proposals(candidate, events, index, settings)
    end_proposals = _end_proposals(candidate, events, index, settings)
    if coverage_facts["status"] in {"incomplete", "unavailable"} and (start_proposals or end_proposals):
        diagnostics.append(
            f"{candidate.candidate_id}: retained boundaries because coverage was "
            f"{coverage_facts['status']}; missing or failed evidence is not inactivity"
        )
        start_proposals, end_proposals = [], []
    start_choice = _choose_proposal(
        candidate,
        start_proposals,
        "start",
        verified,
        gaps,
        candidate.start,
        candidate.end,
        source_duration,
        settings,
        diagnostics,
    )
    end_choice = _choose_proposal(
        candidate,
        end_proposals,
        "end",
        verified,
        gaps,
        start_choice.time if start_choice else candidate.start,
        candidate.end,
        source_duration,
        settings,
        diagnostics,
    )
    start_value = start_choice.time if start_choice else candidate.start
    end_value = end_choice.time if end_choice else candidate.end
    if end_value <= start_value:
        diagnostics.append(f"{candidate.candidate_id}: refined bounds crossed; retained original boundaries")
        start_value, end_value = candidate.start, candidate.end
        start_choice, end_choice = None, None

    used = [item for item in (start_choice, end_choice) if item is not None]
    evidence_refs = _evidence_refs(candidate, events, records, used)
    positive_records = sorted(
        {
            str(item.get("record_id", ""))
            for item in evidence_refs
            if item.get("positive") and str(item.get("record_id", ""))
        }
    )
    confidence = _confidence(
        coverage_facts,
        events,
        used,
        positive_records,
        len(candidate.event_ids) - len(events),
    )
    duration = _duration_info(
        candidate.duration,
        end_value - start_value,
        settings,
        start_choice,
        end_choice,
    )
    uncertain = _uncertainty(confidence, coverage_facts, diagnostics, duration)

    start_adjustment = _adjustment(
        candidate,
        "start",
        start_choice,
        "no verified evidence justified moving the start boundary",
    )
    end_adjustment = _adjustment(
        candidate,
        "end",
        end_choice,
        "no verified evidence justified moving the end boundary",
    )

    checks = ["original_preserved", "interval", "duration", "provenance"]
    if source_duration is not None:
        checks.append("source_bounds")
    checks.append("coverage")
    if start_value < 0 or end_value > (source_duration if source_duration is not None else float("inf")):
        validation_status = "invalid"
    elif coverage_facts["status"] in {"incomplete", "unavailable"}:
        validation_status = "incomplete"
    elif coverage_facts["status"] != "verified" or len(events) < len(candidate.event_ids):
        validation_status = "uncertain"
    else:
        validation_status = "valid"
    validation = {
        "status": validation_status,
        "checks": checks,
        "original_timestamps_preserved": True,
        "coverage_status": coverage_facts["status"],
        "reasons": [*uncertain["reasons"]],
    }

    record = RefinedCandidate(
        candidate_id=candidate.candidate_id,
        source_identity=dict(candidate.source_identity),
        original_candidate=candidate.to_dict(),
        original_start=candidate.start,
        original_end=candidate.end,
        original_duration=candidate.duration,
        start=_round_time(start_value),
        end=_round_time(end_value),
        duration=_round_time(end_value - start_value),
        source_duration=source_duration,
        boundary_adjustments=[start_adjustment, end_adjustment],
        supporting_evidence_refs=evidence_refs,
        contextual_event_refs=_event_refs(events, used),
        coverage=coverage_facts,
        confidence=confidence,
        uncertainty=uncertain,
        duration_info=duration,
        validation=validation,
        provenance={
            "candidate_method": candidate.method,
            "candidate_status": candidate.status,
            "candidate_event_ids": sorted(candidate.event_ids),
            "candidate_evidence_record_ids": sorted(
                str(item.get("record_id", "")) for item in candidate.evidence_refs
            ),
            "discovery_basis": str(candidate.discovery.get("basis", "")),
            "ranking_score": candidate.ranking.get("score") if isinstance(candidate.ranking.get("score"), (int, float)) else None,
            "ranking_rank": candidate.ranking.get("rank") if isinstance(candidate.ranking.get("rank"), int) else None,
            "record_statuses": sorted({str(item.get("status", "unknown")) for item in candidate.evidence_refs}),
        },
        diagnostics=[str(item) for item in candidate.diagnostics],
        parameters=settings.to_dict(),
    )
    return record.validate()


def _adjustment(
    candidate: ClipCandidate,
    side: str,
    proposal: _Proposal | None,
    retained_reason: str,
) -> BoundaryAdjustment:
    original = candidate.start if side == "start" else candidate.end
    if proposal is None:
        return BoundaryAdjustment(
            side=side,
            original=original,
            refined=original,
            delta=0.0,
            status="retained",
            reason=retained_reason,
        )
    return BoundaryAdjustment(
        side=side,
        original=original,
        refined=proposal.time,
        delta=_round_time(proposal.time - original),
        status="applied",
        reason=proposal.reason,
        support_score=proposal.support_score,
        event_ids=sorted(proposal.event_ids),
        record_ids=sorted(proposal.record_ids),
        evidence=sorted(proposal.evidence),
    )


def refine_boundaries(
    candidates: Any,
    *,
    events: Any = None,
    evidence_records: Any = None,
    config: Mapping[str, Any] | None = None,
    source_identity: Mapping[str, Any] | None = None,
    source_duration: Any | None = None,
    cancel: Callable[[], bool] | None = None,
) -> RefinementResult:
    """Refine ranked candidate boundaries without mutating any Stage 2-5 record."""
    diagnostics: list[str] = []
    raw_config = dict(config or {})
    supplied_candidates, ranking_parameters = _coerce_candidates(candidates, diagnostics)
    settings = RefinementConfig.from_mapping(raw_config)
    if "preferred_min_seconds" not in raw_config and "preferred_max_seconds" not in raw_config:
        low = ranking_parameters.get("preferred_min_seconds")
        high = ranking_parameters.get("preferred_max_seconds")
        if low is not None or high is not None:
            settings.preferred_min_seconds = low
            settings.preferred_max_seconds = high
            settings = settings.validated()
            diagnostics.append(
                "used preferred duration range from Stage 5 ranking parameters: "
                f"[{settings.preferred_min_seconds},{settings.preferred_max_seconds}]"
            )

    duration_value: float | None = None
    if source_duration is not None:
        try:
            duration_value = _finite_float(source_duration, "source_duration")
            if duration_value <= 0:
                raise ValueError("source_duration must be positive")
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid source_duration: {str(exc)[:500]}")
            duration_value = None

    identity_hash = ""
    if source_identity is not None:
        if isinstance(source_identity, Mapping):
            identity_hash = canonical_hash(dict(source_identity))
        else:
            diagnostics.append("ignored invalid source_identity")

    supplied_events = _coerce_events(events, diagnostics)
    supplied_records = _coerce_records(evidence_records, diagnostics)
    if identity_hash:
        supplied_events = [
            item for item in supplied_events if canonical_hash(item.source_identity) == identity_hash
        ]
        supplied_records = [
            item for item in supplied_records if canonical_hash(item.source_identity) == identity_hash
        ]
    index = _build_context_index(supplied_events, supplied_records, settings)

    refined: list[RefinedCandidate] = []
    evaluated = 0
    for position, candidate in enumerate(supplied_candidates):
        if cancel is not None and cancel():
            diagnostics.append(f"cancelled while refining candidate {position} of {len(supplied_candidates)}")
            break
        evaluated += 1
        if identity_hash and canonical_hash(candidate.source_identity) != identity_hash:
            diagnostics.append(f"{candidate.candidate_id}: skipped candidate from a different source")
            continue
        if duration_value is not None and (candidate.start < 0 or candidate.end > duration_value + TIME_TOLERANCE):
            diagnostics.append(f"{candidate.candidate_id}: skipped candidate outside source timeline bounds")
            continue
        try:
            refined.append(
                _refine_one(candidate, index, settings, duration_value, diagnostics)
            )
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"{candidate.candidate_id}: refinement failed: {str(exc)[:500]}")

    refined.sort(
        key=lambda item: (
            -(item.provenance.get("ranking_score") or 0.0),
            item.start,
            item.candidate_id,
        )
    )
    changed = sum(
        1
        for item in refined
        if any(adjustment.status == "applied" for adjustment in item.boundary_adjustments)
    )
    if not supplied_candidates:
        diagnostics.append("no candidates supplied; no refinement produced")
    elif not refined:
        diagnostics.append("no candidate could be refined from the supplied evidence")
    return RefinementResult(
        candidates=refined,
        diagnostics=sorted(diagnostics),
        parameters=settings.to_dict(),
        evaluated_count=evaluated,
        changed_count=changed,
        unchanged_count=len(refined) - changed,
        cancelled=any(item.startswith("cancelled") for item in diagnostics),
    )


def refine_ranked_result(
    ranked: Any,
    *,
    events: Any = None,
    evidence_records: Any = None,
    config: Mapping[str, Any] | None = None,
    source_duration: Any | None = None,
    cancel: Callable[[], bool] | None = None,
) -> RefinementResult:
    """Convenience wrapper for a Stage 5 ranking result and its source evidence."""
    return refine_boundaries(
        ranked,
        events=events,
        evidence_records=evidence_records,
        config=config,
        source_duration=source_duration,
        cancel=cancel,
    )


def refinement_documents(values: Iterable[Any]) -> tuple[list[RefinedCandidate], list[str]]:
    """Coerce refinement records or documents, reporting invalid entries separately."""
    records: list[RefinedCandidate] = []
    errors: list[str] = []
    for index, value in enumerate(values):
        try:
            if isinstance(value, RefinedCandidate):
                records.append(copy.deepcopy(value).validate())
            elif isinstance(value, Mapping):
                records.append(RefinedCandidate.from_dict(value))
            else:
                raise TypeError("refinement record must be a RefinedCandidate or an object")
        except (TypeError, ValueError) as exc:
            errors.append(f"index {index}: {str(exc)[:500]}")
    return records, errors
