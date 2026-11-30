"""Phase 9 final clipping intelligence adapter.

This module is additive and isolated. It consumes documents already produced by
the existing Stage 2-7 pipeline and returns a separate, fully serializable
assessment. It does not modify candidates, events, evidence records, the app,
jobs, routes, UI, export, re-edit, or Post-Clip Phases 1-8.

All scores are bounded inspectable heuristics derived from measured evidence.
They are not probabilities, semantic judgements, or claims about viral
performance. No model, network, Ollama, CUDA, or GPU is used.
"""
from __future__ import annotations

import copy
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from candidate_models import window_intersection, window_iou
from timeline_checkpoint import canonical_hash

PHASE9_VERSION = 1
PHASE9_METHOD = "final_clipping_intelligence-v1"
USABLE_EVIDENCE_STATUSES = frozenset({"ok", "degraded"})
UNUSABLE_EVIDENCE_STATUSES = frozenset({"failed", "no_audio", "no_video"})
AUDIO_EVENT_TYPES = frozenset({"silence", "low_activity", "quiet_to_loud", "peak"})
VISUAL_EVENT_TYPES = frozenset({"scene_change", "activity_burst"})
SIGNAL_EVENT_TYPES = AUDIO_EVENT_TYPES | VISUAL_EVENT_TYPES
SETUP_ROLES = frozenset({"buildup", "setup", "before"})
AFTERMATH_ROLES = frozenset({"aftermath", "reaction", "payoff", "after"})


def _finite(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    return number


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _round(value: float, digits: int = 6) -> float:
    return round(float(value), digits)


def _get(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _as_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _as_list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


@dataclass
class IntelligenceConfig:
    """Bounded, documented Phase 9 parameters."""

    requested_length_seconds: float | None = None
    min_length_seconds: float | None = None
    max_length_seconds: float | None = None
    target_count: int | None = None
    min_duration_seconds: float = 0.25
    max_duration_seconds: float = 30.0
    max_boundary_shift_seconds: float = 2.0
    duplicate_iou: float = 0.92
    near_duplicate_iou: float = 0.80
    region_seconds: float = 30.0
    crowding_penalty: float = 0.06
    min_evidence_types: int = 1
    uncertainty_penalty: float = 0.20
    single_signal_factor: float = 0.55

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> IntelligenceConfig:
        values = dict(data or {})
        allowed = {name for name in cls.__dataclass_fields__}
        unknown = [str(name) for name in values if str(name) not in allowed]
        if unknown:
            raise ValueError("unknown Phase 9 configuration key: " + ", ".join(sorted(unknown)))
        config = cls(
            requested_length_seconds=_optional_float(values.get("requested_length_seconds"), "requested_length_seconds"),
            min_length_seconds=_optional_float(values.get("min_length_seconds"), "min_length_seconds"),
            max_length_seconds=_optional_float(values.get("max_length_seconds"), "max_length_seconds"),
            target_count=_optional_int(values.get("target_count"), "target_count"),
            min_duration_seconds=float(values.get("min_duration_seconds", cls.min_duration_seconds)),
            max_duration_seconds=float(values.get("max_duration_seconds", cls.max_duration_seconds)),
            max_boundary_shift_seconds=float(values.get("max_boundary_shift_seconds", cls.max_boundary_shift_seconds)),
            duplicate_iou=float(values.get("duplicate_iou", cls.duplicate_iou)),
            near_duplicate_iou=float(values.get("near_duplicate_iou", cls.near_duplicate_iou)),
            region_seconds=float(values.get("region_seconds", cls.region_seconds)),
            crowding_penalty=float(values.get("crowding_penalty", cls.crowding_penalty)),
            min_evidence_types=int(values.get("min_evidence_types", cls.min_evidence_types)),
            uncertainty_penalty=float(values.get("uncertainty_penalty", cls.uncertainty_penalty)),
            single_signal_factor=float(values.get("single_signal_factor", cls.single_signal_factor)),
        )
        return config.validated()

    def validated(self) -> IntelligenceConfig:
        for name in (
            "min_duration_seconds", "max_duration_seconds", "max_boundary_shift_seconds",
            "duplicate_iou", "near_duplicate_iou", "region_seconds", "crowding_penalty",
            "uncertainty_penalty", "single_signal_factor",
        ):
            value = _finite(getattr(self, name), name)
            if value < 0:
                raise ValueError(f"{name} cannot be negative")
            setattr(self, name, value)
        if self.min_duration_seconds <= 0 or self.max_duration_seconds <= 0:
            raise ValueError("duration bounds must be positive")
        if self.max_duration_seconds < self.min_duration_seconds:
            raise ValueError("max_duration_seconds cannot be below min_duration_seconds")
        if self.region_seconds <= 0 or self.max_boundary_shift_seconds <= 0:
            raise ValueError("region and boundary bounds must be positive")
        if not 0 <= self.near_duplicate_iou <= self.duplicate_iou <= 1:
            raise ValueError("duplicate thresholds are invalid")
        if not 0 <= self.crowding_penalty <= 1 or not 0 <= self.uncertainty_penalty <= 1:
            raise ValueError("penalties must lie in [0, 1]")
        if not 0 <= self.single_signal_factor <= 1:
            raise ValueError("single_signal_factor must lie in [0, 1]")
        if isinstance(self.min_evidence_types, bool) or not isinstance(self.min_evidence_types, int) or self.min_evidence_types < 0:
            raise ValueError("min_evidence_types must be a non-negative integer")
        if self.target_count is not None and self.target_count < 0:
            raise ValueError("target_count cannot be negative")
        if self.requested_length_seconds is not None and self.requested_length_seconds <= 0:
            raise ValueError("requested_length_seconds must be positive")
        if self.min_length_seconds is not None and self.min_length_seconds < 0:
            raise ValueError("min_length_seconds cannot be negative")
        if self.max_length_seconds is not None and self.max_length_seconds <= 0:
            raise ValueError("max_length_seconds must be positive")
        if (
            self.min_length_seconds is not None
            and self.max_length_seconds is not None
            and self.max_length_seconds < self.min_length_seconds
        ):
            raise ValueError("configured length range is inverted")
        return self

    def duration_bounds(self) -> tuple[float, float]:
        if self.requested_length_seconds is not None:
            upper = self.requested_length_seconds
            lower = self.min_length_seconds
            if lower is None:
                lower = min(upper, max(self.min_duration_seconds, upper / 2.0))
        else:
            lower = self.min_length_seconds if self.min_length_seconds is not None else self.min_duration_seconds
            upper = self.max_length_seconds if self.max_length_seconds is not None else self.max_duration_seconds
        return max(0.0, lower), max(0.0, upper)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PHASE9_VERSION,
            "method": PHASE9_METHOD,
            "requested_length_seconds": self.requested_length_seconds,
            "min_length_seconds": self.min_length_seconds,
            "max_length_seconds": self.max_length_seconds,
            "target_count": self.target_count,
            "min_duration_seconds": self.min_duration_seconds,
            "max_duration_seconds": self.max_duration_seconds,
            "max_boundary_shift_seconds": self.max_boundary_shift_seconds,
            "duplicate_iou": self.duplicate_iou,
            "near_duplicate_iou": self.near_duplicate_iou,
            "region_seconds": self.region_seconds,
            "crowding_penalty": self.crowding_penalty,
            "min_evidence_types": self.min_evidence_types,
            "uncertainty_penalty": self.uncertainty_penalty,
            "single_signal_factor": self.single_signal_factor,
            "duration_bounds": list(self.duration_bounds()),
        }


def _optional_float(value: Any, name: str) -> float | None:
    if value is None:
        return None
    return _finite(value, name)


def _optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    return value


@dataclass
class CoverageAudit:
    status: str
    complete: bool
    total_seconds: float
    covered_seconds: float
    gap_seconds: float
    coverage_ratio: float
    gaps: list[dict[str, Any]]
    unavailable_regions: list[dict[str, Any]]
    planned_chunks: int
    completed_chunks: int
    failed_chunks: int
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "complete": self.complete,
            "total_seconds": _round(self.total_seconds),
            "covered_seconds": _round(self.covered_seconds),
            "gap_seconds": _round(self.gap_seconds),
            "coverage_ratio": _round(self.coverage_ratio),
            "gaps": copy.deepcopy(self.gaps),
            "unavailable_regions": copy.deepcopy(self.unavailable_regions),
            "planned_chunks": self.planned_chunks,
            "completed_chunks": self.completed_chunks,
            "failed_chunks": self.failed_chunks,
            "diagnostics": list(self.diagnostics),
        }


@dataclass
class EvidenceSummary:
    record_count: int
    usable_count: int
    evidence_types: list[str]
    statuses: list[str]
    event_types: list[str]
    signal_count: int
    evidence_quality: float
    record_ids: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_count": self.record_count,
            "usable_count": self.usable_count,
            "evidence_types": list(self.evidence_types),
            "statuses": list(self.statuses),
            "event_types": list(self.event_types),
            "signal_count": self.signal_count,
            "evidence_quality": _round(self.evidence_quality),
            "record_ids": list(self.record_ids),
        }


@dataclass
class StructureAssessment:
    phases: dict[str, int]
    phase_coverage: float
    role_evidence: list[str]
    evidence_refs: list[str]
    diagnostics: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "phases": dict(self.phases),
            "phase_coverage": _round(self.phase_coverage),
            "role_evidence": list(self.role_evidence),
            "evidence_refs": list(self.evidence_refs),
            "diagnostics": list(self.diagnostics),
            "interpretation": "temporal-position-only; not semantic setup/payoff proof",
        }


@dataclass
class ExceptionalAssessment:
    classification: str
    confidence: float
    reasons: list[str]
    evidence_refs: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "classification": self.classification,
            "confidence": _round(self.confidence),
            "reasons": list(self.reasons),
            "evidence_refs": list(self.evidence_refs),
            "interpretation": "evidence-supported exceptional signal, not a verified game event or kill count",
        }


@dataclass
class BoundaryAssessment:
    proposed_start: float
    proposed_end: float
    start_shift: float
    end_shift: float
    support: list[str]
    retained_reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposed_start": _round(self.proposed_start),
            "proposed_end": _round(self.proposed_end),
            "start_shift": _round(self.start_shift),
            "end_shift": _round(self.end_shift),
            "support": list(self.support),
            "retained_reasons": list(self.retained_reasons),
        }


@dataclass
class DurationAssessment:
    start: float
    end: float
    duration: float
    lower_bound: float
    upper_bound: float
    within_settings: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": _round(self.start),
            "end": _round(self.end),
            "duration": _round(self.duration),
            "lower_bound": _round(self.lower_bound),
            "upper_bound": _round(self.upper_bound),
            "within_settings": self.within_settings,
            "reason": self.reason,
        }


@dataclass
class CandidateAssessment:
    assessment_id: str
    candidate_id: str
    start: float
    end: float
    duration: float
    source_identity: dict[str, Any]
    evidence: EvidenceSummary
    structure: StructureAssessment
    exceptional: ExceptionalAssessment
    boundaries: BoundaryAssessment
    duration_info: DurationAssessment
    components: dict[str, float]
    base_score: float
    final_score: float = 0.0
    confidence: float = 0.0
    rank: int | None = None
    uniqueness: float = 0.0
    rejected: bool = False
    rejection_reasons: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "assessment_id": self.assessment_id,
            "candidate_id": self.candidate_id,
            "start": _round(self.start),
            "end": _round(self.end),
            "duration": _round(self.duration),
            "source_identity": copy.deepcopy(self.source_identity),
            "evidence": self.evidence.to_dict(),
            "structure": self.structure.to_dict(),
            "exceptional": self.exceptional.to_dict(),
            "boundaries": self.boundaries.to_dict(),
            "duration_info": self.duration_info.to_dict(),
            "components": {key: _round(value) for key, value in self.components.items()},
            "base_score": _round(self.base_score),
            "final_score": _round(self.final_score),
            "confidence": _round(self.confidence),
            "rank": self.rank,
            "uniqueness": _round(self.uniqueness),
            "rejected": self.rejected,
            "rejection_reasons": list(self.rejection_reasons),
            "diagnostics": list(self.diagnostics),
        }


@dataclass
class Phase9Result:
    coverage: CoverageAudit
    assessments: list[CandidateAssessment] = field(default_factory=list)
    selected: list[CandidateAssessment] = field(default_factory=list)
    rejected: list[CandidateAssessment] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)
    elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PHASE9_VERSION,
            "method": PHASE9_METHOD,
            "coverage": self.coverage.to_dict(),
            "assessments": [item.to_dict() for item in self.assessments],
            "selected": [item.to_dict() for item in self.selected],
            "rejected": [item.to_dict() for item in self.rejected],
            "diagnostics": list(self.diagnostics),
            "parameters": copy.deepcopy(self.parameters),
            "elapsed_seconds": _round(self.elapsed_seconds),
        }


def build_coverage_audit(report: Any, *, source_duration: float | None = None) -> CoverageAudit:
    """Audit Stage coverage without ever claiming unverified regions as covered."""
    source = _as_mapping(report)
    coverage = _as_mapping(source.get("coverage"))
    evidence = _as_mapping(source.get("evidence"))
    chunk = _as_mapping(source.get("chunk"))
    diagnostics: list[str] = []
    total = _finite(coverage.get("total_seconds", source_duration or 0.0), "coverage.total_seconds")
    if total <= 0 and source_duration is not None:
        total = _finite(source_duration, "source_duration")
    covered = _finite(coverage.get("covered_seconds", 0.0), "coverage.covered_seconds")
    gap_seconds = _finite(coverage.get("gap_seconds", 0.0), "coverage.gap_seconds")
    ratio = _finite(coverage.get("coverage_ratio", covered / total if total else 0.0), "coverage.coverage_ratio")
    status = str(coverage.get("status", "unknown"))
    complete = bool(coverage.get("complete", False)) and status == "complete" and gap_seconds <= 1e-9
    gaps: list[dict[str, Any]] = []
    unavailable: list[dict[str, Any]] = []
    for entry in _as_list(coverage.get("gaps")):
        item = _as_mapping(entry)
        gap = {
            "start": _finite(item.get("start", 0.0), "gap.start"),
            "end": _finite(item.get("end", 0.0), "gap.end"),
            "reason": str(item.get("reason", "timeline coverage gap")),
        }
        gaps.append(gap)
        unavailable.append(dict(gap))
    for entry in _as_list(evidence.get("chunk_results")):
        result = _as_mapping(entry)
        if str(result.get("status", "")) in {"failed", "retryable", "unverified", "canceled", "attempted"}:
            unavailable.append({
                "chunk_id": str(result.get("chunk_id", "")),
                "status": str(result.get("status", "unknown")),
                "errors": [str(value) for value in _as_list(result.get("errors"))],
            })
    if not complete:
        diagnostics.append("Phase 9 selection withheld: timeline coverage is not complete")
    return CoverageAudit(
        status=status,
        complete=complete,
        total_seconds=total,
        covered_seconds=covered,
        gap_seconds=gap_seconds,
        coverage_ratio=_clamp(ratio),
        gaps=gaps,
        unavailable_regions=unavailable,
        planned_chunks=int(chunk.get("planned", 0) or 0),
        completed_chunks=int(chunk.get("processed", 0) or coverage.get("completed_chunks", 0) or 0),
        failed_chunks=int(_as_mapping(source.get("retry")).get("failed", 0) or 0),
        diagnostics=diagnostics,
    )


def _collect_records(pipeline_result: Any, override: Sequence[Any] | None) -> list[dict[str, Any]]:
    raw: list[Any] = []
    if override is not None:
        raw.extend(override)
    else:
        report = _as_mapping(_get(pipeline_result, "report", {}))
        report_evidence = _as_mapping(report.get("evidence"))
        raw.extend(_as_list(report_evidence.get("records")))
        for candidate in _as_list(_get(pipeline_result, "candidates", [])):
            raw.extend(_as_list(_get(candidate, "evidence_records", [])))
    records: dict[str, dict[str, Any]] = {}
    for item in raw:
        record = _as_mapping(item)
        record_id = str(record.get("record_id", ""))
        if not record_id:
            record_id = canonical_hash(record)[:24]
        records.setdefault(record_id, copy.deepcopy(record))
    return [records[key] for key in sorted(records)]


def _event_refs(candidate: Any) -> list[dict[str, Any]]:
    refinement = _as_mapping(_get(candidate, "refinement", {}))
    return [_as_mapping(item) for item in _as_list(refinement.get("contextual_event_refs"))]


def _record_events(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [_as_mapping(item) for item in _as_list(record.get("events"))]


def _overlaps(event: Mapping[str, Any], start: float, end: float) -> bool:
    try:
        event_start = _finite(event.get("start"), "event.start")
        event_end = _finite(event.get("end"), "event.end")
    except ValueError:
        return False
    return window_intersection(event_start, event_end, start, end) > 0


def summarize_evidence(
    records: Sequence[Mapping[str, Any]],
    refs: Sequence[Mapping[str, Any]],
    start: float,
    end: float,
) -> tuple[EvidenceSummary, dict[str, Any]]:
    window_records: list[Mapping[str, Any]] = []
    for record in records:
        try:
            record_start = _finite(record.get("start"), "record.start")
            record_end = _finite(record.get("end"), "record.end")
        except ValueError:
            continue
        if window_intersection(record_start, record_end, start, end) > 0:
            window_records.append(record)
    usable = [record for record in window_records if str(record.get("status")) in USABLE_EVIDENCE_STATUSES]
    types = sorted({str(record.get("evidence_type", "")) for record in usable if record.get("evidence_type")})
    statuses = sorted({str(record.get("status", "unknown")) for record in window_records})
    event_types: set[str] = set()
    signal_count = 0
    audio_intensity = 0.0
    visual_intensity = 0.0
    audio_by_type: dict[str, int] = {}
    visual_by_type: dict[str, int] = {}
    event_windows: list[dict[str, Any]] = []
    measurements_refs: list[dict[str, Any]] = []
    for record in usable:
        measurements = _as_mapping(record.get("measurements"))
        measurements_refs.append(measurements)
        kind = str(record.get("evidence_type", ""))
        if "max_rms" in measurements:
            try:
                audio_intensity = max(audio_intensity, _clamp(_finite(measurements["max_rms"], "max_rms") / 0.3))
            except ValueError:
                pass
        if "max_abs_diff" in measurements:
            try:
                visual_intensity = max(visual_intensity, _clamp(_finite(measurements["max_abs_diff"], "max_abs_diff") / 60.0))
            except ValueError:
                pass
        for event in _record_events(record):
            if not _overlaps(event, start, end):
                continue
            event_type = str(event.get("type", ""))
            if event_type not in SIGNAL_EVENT_TYPES:
                continue
            event_types.add(event_type)
            signal_count += 1
            copied = copy.deepcopy(event)
            copied["evidence_type"] = kind
            event_windows.append(copied)
            if event_type in AUDIO_EVENT_TYPES:
                audio_by_type[event_type] = audio_by_type.get(event_type, 0) + 1
                if event_type == "peak":
                    try:
                        audio_intensity = max(audio_intensity, _clamp(_finite(event.get("rms"), "rms") / 0.3))
                    except ValueError:
                        pass
            if event_type in VISUAL_EVENT_TYPES:
                visual_by_type[event_type] = visual_by_type.get(event_type, 0) + 1
    for ref in refs:
        ref_type = str(ref.get("event_status", ""))
        if ref_type:
            statuses.append("event:" + ref_type)
        roles = [str(value) for value in _as_list(ref.get("roles"))]
        if roles:
            event_types.update(role for role in roles if role in SIGNAL_EVENT_TYPES)
    quality = len(usable) / len(window_records) if window_records else 0.0
    summary = EvidenceSummary(
        record_count=len(window_records),
        usable_count=len(usable),
        evidence_types=types,
        statuses=sorted(set(statuses)),
        event_types=sorted(event_types),
        signal_count=signal_count,
        evidence_quality=_round(quality),
        record_ids=[str(item.get("record_id", "")) for item in usable if item.get("record_id")],
    )
    features = {
        "audio_intensity": _round(audio_intensity),
        "visual_intensity": _round(visual_intensity),
        "audio_events": audio_by_type,
        "visual_events": visual_by_type,
        "event_windows": event_windows,
        "measurements": measurements_refs,
        "cross_chunk": len({str(ref.get("chunk_ids", "")) for ref in refs}) > 1 or any(
            len(_as_list(ref.get("chunk_ids"))) > 1 for ref in refs
        ),
    }
    return summary, features


def assess_structure(
    refs: Sequence[Mapping[str, Any]],
    features: Mapping[str, Any],
    start: float,
    end: float,
) -> StructureAssessment:
    phases = {"setup": 0, "action": 0, "reaction": 0, "payoff": 0}
    role_evidence: list[str] = []
    evidence_refs: list[str] = []
    diagnostics: list[str] = []
    span = max(1e-9, end - start)
    for ref in refs:
        roles = {str(value) for value in _as_list(ref.get("roles"))}
        ref_start = _finite(ref.get("start", start), "ref.start") if ref.get("start") is not None else start
        ref_end = _finite(ref.get("end", end), "ref.end") if ref.get("end") is not None else end
        position = ((ref_start + ref_end) / 2.0 - start) / span
        if position < 0.34:
            phases["setup"] += 1
            role_evidence.append("setup")
        elif position < 0.72:
            phases["action"] += 1
            role_evidence.append("action")
        else:
            phases["reaction"] += 1
            if roles & AFTERMATH_ROLES:
                phases["payoff"] += 1
                role_evidence.append("payoff")
        evidence_refs.append(str(ref.get("event_id", "")))
    for event in _as_list(features.get("event_windows")):
        item = _as_mapping(event)
        position = (_finite(item.get("start", start), "event.start") - start) / span
        phase = "setup" if position < 0.34 else "action" if position < 0.72 else "reaction"
        phases[phase] += 1
        if phase == "reaction" and str(item.get("type")) in {"peak", "quiet_to_loud"}:
            phases["payoff"] += 1
    if not any(phases.values()):
        diagnostics.append("no temporal structure evidence inside candidate window")
    return StructureAssessment(
        phases=phases,
        phase_coverage=_round(sum(1 for value in phases.values() if value > 0) / 4.0),
        role_evidence=sorted(set(role_evidence)),
        evidence_refs=sorted({value for value in evidence_refs if value}),
        diagnostics=diagnostics,
    )


def assess_exceptional(
    summary: EvidenceSummary,
    structure: StructureAssessment,
    features: Mapping[str, Any],
) -> ExceptionalAssessment:
    reasons: list[str] = []
    refs = [record_id for record_id in summary.record_ids if record_id]
    distinct_types = len(summary.evidence_types)
    event_count = len(summary.event_types)
    cross_chunk = bool(features.get("cross_chunk"))
    if distinct_types >= 2:
        reasons.append("two or more evidence types support the same bounded window")
    if event_count >= 2:
        reasons.append("multiple distinct measured signals were retained")
    if cross_chunk:
        reasons.append("support spans adjacent chunks with verified continuity")
    if structure.phase_coverage >= 0.5:
        reasons.append("temporal setup/action/reaction positions are populated")
    strength = 0.15 * distinct_types + 0.12 * event_count + 0.10 * int(cross_chunk) + 0.10 * structure.phase_coverage
    if distinct_types >= 2 and event_count >= 2 and structure.phase_coverage >= 0.5:
        classification = "supported"
    elif distinct_types or event_count:
        classification = "uncertain"
    else:
        classification = "unverified"
        reasons.append("insufficient evidence to classify the event as exceptional")
    return ExceptionalAssessment(
        classification=classification,
        confidence=_round(_clamp(strength)),
        reasons=reasons,
        evidence_refs=refs[:50],
    )


def assess_boundaries(
    refs: Sequence[Mapping[str, Any]],
    features: Mapping[str, Any],
    start: float,
    end: float,
    source_duration: float,
    config: IntelligenceConfig,
) -> BoundaryAssessment:
    proposed_start = start
    proposed_end = end
    support: list[str] = []
    retained: list[str] = []
    for ref in refs:
        roles = {str(value) for value in _as_list(ref.get("roles"))}
        ref_id = str(ref.get("event_id", ""))
        if ref.get("start") is None or ref.get("end") is None:
            continue
        ref_start = _finite(ref.get("start"), "ref.start")
        ref_end = _finite(ref.get("end"), "ref.end")
        if roles & SETUP_ROLES and ref_end <= start + 1e-6:
            shift = start - ref_start
            if 0 < shift <= config.max_boundary_shift_seconds:
                proposed_start = min(proposed_start, max(0.0, ref_start))
                support.append(ref_id or "setup_event")
        if roles & AFTERMATH_ROLES and ref_start >= end - 1e-6:
            shift = ref_end - end
            if 0 < shift <= config.max_boundary_shift_seconds:
                proposed_end = min(source_duration, max(proposed_end, ref_end))
                support.append(ref_id or "aftermath_event")
    if proposed_start >= proposed_end:
        proposed_start, proposed_end = start, end
        retained.append("proposed context extension was invalid; original bounds retained")
    for event in _as_list(features.get("event_windows")):
        item = _as_mapping(event)
        event_type = str(item.get("type"))
        event_start = _finite(item.get("start"), "event.start")
        event_end = _finite(item.get("end"), "event.end")
        if event_type == "silence" and event_start <= start + 0.25 and event_end > start:
            retained.append("leading silence supports retaining or trimming the start")
        if event_type == "peak" and event_end >= end - 0.25:
            retained.append("late audio peak supports retaining the reaction window")
    if not support:
        retained.append("no verified setup/aftermath extension within the configured shift limit")
    return BoundaryAssessment(
        proposed_start=_round(proposed_start),
        proposed_end=_round(proposed_end),
        start_shift=_round(start - proposed_start),
        end_shift=_round(proposed_end - end),
        support=sorted({value for value in support if value}),
        retained_reasons=retained,
    )


def assess_duration(
    boundaries: BoundaryAssessment,
    start: float,
    end: float,
    source_duration: float,
    config: IntelligenceConfig,
) -> tuple[DurationAssessment, list[str]]:
    lower, upper = config.duration_bounds()
    upper = min(upper, config.max_duration_seconds, source_duration)
    lower = min(lower, upper)
    reasons: list[str] = []
    proposed_start = max(0.0, min(boundaries.proposed_start, source_duration))
    proposed_end = max(proposed_start + 1e-9, min(boundaries.proposed_end, source_duration))
    duration = proposed_end - proposed_start
    if duration < lower:
        if end - start >= lower - 1e-9:
            proposed_start, proposed_end = start, end
            duration = end - start
            reasons.append("context proposal was shorter than the configured minimum; original bounds retained")
        else:
            reasons.append("candidate cannot satisfy the minimum duration without violating source or settings")
    if duration > upper + 1e-9:
        if end - start <= upper + 1e-9:
            proposed_start, proposed_end = start, end
            duration = end - start
            reasons.append("context proposal was longer than the requested length; original bounds retained")
        else:
            reasons.append("candidate requires more context than the requested length allows")
    within = lower - 1e-9 <= duration <= upper + 1e-9
    return DurationAssessment(
        start=_round(proposed_start),
        end=_round(proposed_end),
        duration=_round(duration),
        lower_bound=_round(lower),
        upper_bound=_round(upper),
        within_settings=within,
        reason="; ".join(reasons) or "proposed bounds fit the configured duration range",
    ), reasons


def _components(
    summary: EvidenceSummary,
    features: Mapping[str, Any],
    structure: StructureAssessment,
    exceptional: ExceptionalAssessment,
    boundaries: BoundaryAssessment,
    duration: DurationAssessment,
    config: IntelligenceConfig,
) -> dict[str, float]:
    audio = _clamp(float(features.get("audio_intensity", 0.0)))
    visual = _clamp(float(features.get("visual_intensity", 0.0)))
    audio_events = _as_mapping(features.get("audio_events"))
    visual_events = _as_mapping(features.get("visual_events"))
    sudden = _clamp(int(audio_events.get("quiet_to_loud", 0)) / 2.0)
    changes = _clamp(int(visual_events.get("scene_change", 0)) / 2.0)
    bursts = _clamp(int(visual_events.get("activity_burst", 0)) / 3.0)
    late_audio = _clamp(
        (int(audio_events.get("peak", 0)) + int(audio_events.get("quiet_to_loud", 0))) / 3.0
    )
    setup = _clamp(structure.phases.get("setup", 0) / 2.0)
    action = _clamp(structure.phases.get("action", 0) / 3.0)
    reaction = _clamp(structure.phases.get("reaction", 0) / 2.0)
    payoff = _clamp(structure.phases.get("payoff", 0) / 2.0)
    evidence_quality = summary.evidence_quality
    confidence = exceptional.confidence
    boundary_quality = _clamp(
        1.0 - (abs(boundaries.start_shift) + abs(boundaries.end_shift)) / (2.0 * config.max_boundary_shift_seconds)
    ) if boundaries.support else 0.6
    lower, upper = config.duration_bounds()
    if upper > lower:
        fit = _clamp(1.0 - abs(duration.duration - (lower + upper) / 2.0) / max(1e-9, (upper - lower) / 2.0))
    else:
        fit = 1.0 if duration.within_settings else 0.0
    components = {
        "event_significance": _round(_clamp(0.5 * audio + 0.5 * visual)),
        "context_quality": _round(_clamp(0.5 * setup + 0.3 * action + 0.2 * payoff)),
        "hook_strength": _round(_clamp(0.6 * sudden + 0.6 * changes + 0.3 * setup)),
        "surprise": _round(_clamp(0.6 * sudden + 0.6 * changes + 0.3 * bursts)),
        "emotional_intensity": _round(audio),
        "action_significance": _round(_clamp(0.6 * visual + 0.4 * min(audio, visual))),
        "outcome_payoff": _round(_clamp(0.7 * payoff + 0.3 * reaction)),
        "reaction": _round(_clamp(0.7 * late_audio + 0.3 * reaction)),
        "narrative_completeness": _round(structure.phase_coverage),
        "boundary_quality": _round(boundary_quality),
        "candidate_uniqueness": 0.0,
        "replayability": _round(_clamp(0.5 * changes + 0.3 * bursts + 0.2 * action)),
        "viewer_interest": _round(_clamp(0.4 * structure.phase_coverage + 0.3 * evidence_quality + 0.3 * payoff)),
        "audio_evidence": _round(audio if "audio" in summary.evidence_types else 0.0),
        "visual_evidence": _round(visual if "visual" in summary.evidence_types else 0.0),
        "transcript_evidence": 0.0,
        "confidence": _round(confidence),
        "evidence_quality": _round(evidence_quality),
        "duration_fit": _round(fit),
    }
    return components


def _base_score(components: Mapping[str, float], summary: EvidenceSummary) -> float:
    positive_keys = (
        "event_significance", "context_quality", "hook_strength", "surprise",
        "emotional_intensity", "action_significance", "outcome_payoff", "reaction",
        "narrative_completeness", "boundary_quality", "replayability", "viewer_interest",
        "audio_evidence", "visual_evidence", "confidence", "evidence_quality", "duration_fit",
    )
    total = sum(float(components.get(key, 0.0)) for key in positive_keys)
    weighted = total / len(positive_keys)
    families = len(summary.evidence_types)
    diversity_factor = 0.55 + 0.45 * min(1.0, families / 3.0)
    uncertainty = max(0.0, 1.0 - summary.evidence_quality)
    return _round(_clamp(weighted * diversity_factor * (1.0 - 0.20 * uncertainty)))


def _assess_one(
    candidate: Any,
    records: Sequence[Mapping[str, Any]],
    source_duration: float,
    config: IntelligenceConfig,
) -> CandidateAssessment:
    start = _finite(_get(candidate, "start"), "candidate.start")
    end = _finite(_get(candidate, "end"), "candidate.end")
    if not 0 <= start < end <= source_duration + 1e-6:
        raise ValueError("candidate interval is outside the source timeline")
    refinement = _as_mapping(_get(candidate, "refinement", {}))
    provenance = _as_mapping(refinement.get("provenance"))
    candidate_id = str(
        provenance.get("candidate_id")
        or refinement.get("candidate_id")
        or _get(candidate, "candidate_id", "")
        or canonical_hash({"start": start, "end": end, "event_ids": _as_list(_get(candidate, "event_ids", []))})[:24]
    )
    refs = _event_refs(candidate)
    summary, features = summarize_evidence(records, refs, start, end)
    structure = assess_structure(refs, features, start, end)
    exceptional = assess_exceptional(summary, structure, features)
    boundaries = assess_boundaries(refs, features, start, end, source_duration, config)
    duration_assessment, duration_reasons = assess_duration(boundaries, start, end, source_duration, config)
    components = _components(summary, features, structure, exceptional, boundaries, duration_assessment, config)
    base_score = _base_score(components, summary)
    rejection_reasons: list[str] = []
    diagnostics: list[str] = []
    if len(summary.evidence_types) < config.min_evidence_types:
        rejection_reasons.append("insufficient distinct evidence types")
    if summary.record_count and summary.usable_count == 0:
        rejection_reasons.append("all evidence records in the window are unusable")
    if not summary.record_count and not refs:
        rejection_reasons.append("no supporting evidence or event context")
    if not duration_assessment.within_settings:
        rejection_reasons.append("candidate cannot satisfy the configured duration range")
    rejection_reasons.extend(duration_reasons)
    if exceptional.classification == "unverified":
        diagnostics.append("exceptional-event classification withheld due to weak evidence")
    assessment_id = canonical_hash({
        "method": PHASE9_METHOD,
        "candidate_id": candidate_id,
        "source": _as_mapping(_get(candidate, "source_identity", {})),
        "start": _round(start),
        "end": _round(end),
        "event_ids": sorted(str(value) for value in _as_list(_get(candidate, "event_ids", []))),
    })
    return CandidateAssessment(
        assessment_id=assessment_id,
        candidate_id=candidate_id,
        start=_round(start),
        end=_round(end),
        duration=_round(end - start),
        source_identity=copy.deepcopy(_as_mapping(_get(candidate, "source_identity", {}))),
        evidence=summary,
        structure=structure,
        exceptional=exceptional,
        boundaries=boundaries,
        duration_info=duration_assessment,
        components=components,
        base_score=base_score,
        confidence=exceptional.confidence,
        rejected=bool(rejection_reasons),
        rejection_reasons=sorted(set(rejection_reasons)),
        diagnostics=diagnostics,
    )


def _rank(
    assessments: list[CandidateAssessment],
    config: IntelligenceConfig,
) -> tuple[list[CandidateAssessment], list[CandidateAssessment]]:
    ordered = sorted(
        assessments,
        key=lambda item: (-item.base_score, item.start, item.candidate_id, item.assessment_id),
    )
    accepted: list[CandidateAssessment] = []
    rejected: list[CandidateAssessment] = []
    for assessment in ordered:
        reasons = list(assessment.rejection_reasons)
        max_iou = 0.0
        duplicate_of = ""
        for chosen in accepted:
            iou = window_iou(assessment.start, assessment.end, chosen.start, chosen.end)
            if iou > max_iou:
                max_iou, duplicate_of = iou, chosen.assessment_id
            same_events = bool(set(assessment.structure.evidence_refs) & set(chosen.structure.evidence_refs))
            if iou >= config.duplicate_iou or (same_events and iou >= config.near_duplicate_iou):
                reasons.append(f"duplicate or near-duplicate of {duplicate_of}")
                break
        if reasons:
            assessment.rejected = True
            assessment.rejection_reasons = sorted(set(reasons))
            assessment.uniqueness = _round(1.0 - max_iou)
            assessment.final_score = 0.0
            rejected.append(assessment)
            continue
        if config.target_count is not None and len(accepted) >= config.target_count:
            assessment.rejected = True
            assessment.rejection_reasons = sorted(set(reasons + ["beyond requested candidate count"]))
            assessment.uniqueness = _round(1.0 - max_iou)
            assessment.final_score = 0.0
            rejected.append(assessment)
            continue
        crowding = sum(
            1 for chosen in accepted
            if abs(chosen.start - assessment.start) <= config.region_seconds
        )
        uniqueness = _clamp((1.0 - max_iou) * (1.0 - config.crowding_penalty * crowding))
        assessment.uniqueness = _round(uniqueness)
        assessment.components["candidate_uniqueness"] = _round(uniqueness)
        assessment.final_score = _round(_clamp(assessment.base_score * (0.75 + 0.25 * uniqueness)))
        accepted.append(assessment)
    accepted.sort(key=lambda item: (-item.final_score, item.start, item.candidate_id, item.assessment_id))
    for index, assessment in enumerate(accepted, 1):
        assessment.rank = index
    return accepted, rejected


def analyze(
    pipeline_result: Any,
    *,
    config: Mapping[str, Any] | IntelligenceConfig | None = None,
    records: Sequence[Any] | None = None,
    source_duration: float | None = None,
) -> Phase9Result:
    """Analyze an existing Stage pipeline result without mutating it."""
    started = time.perf_counter()
    settings = config if isinstance(config, IntelligenceConfig) else IntelligenceConfig.from_mapping(config)
    report = _as_mapping(_get(pipeline_result, "report", {}))
    coverage = build_coverage_audit(report, source_duration=source_duration)
    duration = source_duration if source_duration is not None else coverage.total_seconds
    duration = _finite(duration, "source_duration")
    if duration <= 0:
        raise ValueError("source_duration must be positive")
    diagnostics = list(coverage.diagnostics)
    if _get(pipeline_result, "cancelled", False):
        diagnostics.append("Phase 9 selection withheld: pipeline was cancelled")
    if not _get(pipeline_result, "complete", True):
        diagnostics.append("Phase 9 selection withheld: pipeline result is incomplete")
    collected = _collect_records(pipeline_result, records)
    assessments: list[CandidateAssessment] = []
    for raw_candidate in _as_list(_get(pipeline_result, "candidates", [])):
        try:
            candidate = _as_mapping(raw_candidate)
            if not candidate and hasattr(raw_candidate, "to_dict"):
                candidate = _as_mapping(raw_candidate.to_dict())
            assessments.append(_assess_one(raw_candidate, collected, duration, settings))
        except (TypeError, ValueError, KeyError) as exc:
            diagnostics.append(f"Phase 9 candidate skipped: {str(exc)[:400]}")
    selected: list[CandidateAssessment] = []
    rejected: list[CandidateAssessment] = []
    if coverage.complete and not _get(pipeline_result, "cancelled", False) and _get(pipeline_result, "complete", True):
        selected, rejected = _rank(assessments, settings)
    else:
        for assessment in assessments:
            assessment.rejected = True
            assessment.rejection_reasons = sorted(
                set(assessment.rejection_reasons + ["upstream coverage or completion gate failed"])
            )
            assessment.final_score = 0.0
            rejected.append(assessment)
    diagnostics = sorted(set(diagnostics))
    return Phase9Result(
        coverage=coverage,
        assessments=assessments,
        selected=selected,
        rejected=rejected,
        diagnostics=diagnostics,
        parameters=settings.to_dict(),
        elapsed_seconds=time.perf_counter() - started,
    )
