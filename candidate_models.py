"""Serializable candidate records for the Stage 5 discovery foundation.

A candidate is a bounded source-relative window derived from Stage 4 contextual
events. It carries provenance, quality components and ranking diagnostics, but
never claims semantic meaning or viral probability.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from timeline import finite_decimal
from timeline_checkpoint import CheckpointError, canonical_hash

CANDIDATE_SCHEMA_VERSION = 1
DISCOVERY_METHOD = "event_context_windows-v1"
RANKING_METHOD = "evidence_grounded_global-v1"

VALID_CANDIDATE_STATUSES = frozenset({"discovered", "uncertain", "incomplete", "ranked", "discarded"})
VALID_VALIDATION_STATUSES = frozenset({"valid", "invalid"})
VALID_CERTAINTY_LEVELS = frozenset({"multi_signal", "single_signal", "weak", "incomplete"})
VALID_EVIDENCE_TYPES = frozenset({"audio", "visual"})
TIME_TOLERANCE = 1e-6


class CandidateStatus(str, Enum):
    """Lifecycle state of one bounded candidate window."""

    DISCOVERED = "discovered"
    UNCERTAIN = "uncertain"
    INCOMPLETE = "incomplete"
    RANKED = "ranked"
    DISCARDED = "discarded"


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def window_intersection(
    left_start: float,
    left_end: float,
    right_start: float,
    right_end: float,
) -> float:
    """Return the positive overlap length between two bounded windows."""
    return max(0.0, min(left_end, right_end) - max(left_start, right_start))


def window_iou(
    left_start: float,
    left_end: float,
    right_start: float,
    right_end: float,
) -> float:
    """Return intersection-over-union for two bounded windows."""
    intersection = window_intersection(left_start, left_end, right_start, right_end)
    if intersection <= 0:
        return 0.0
    left_length = max(0.0, left_end - left_start)
    right_length = max(0.0, right_end - right_start)
    union = left_length + right_length - intersection
    return intersection / union if union > 0 else 0.0


@dataclass
class ClipCandidate:
    """One deterministic candidate window with evidence-grounded metadata."""

    schema_version: int = CANDIDATE_SCHEMA_VERSION
    candidate_id: str = ""
    source_identity: dict[str, Any] = field(default_factory=dict)
    method: str = DISCOVERY_METHOD
    status: str = CandidateStatus.DISCOVERED.value
    start: float = 0.0
    end: float = 0.0
    duration: float = 0.0
    event_ids: list[str] = field(default_factory=list)
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    relationships: dict[str, Any] = field(default_factory=dict)
    discovery: dict[str, Any] = field(default_factory=dict)
    support: dict[str, Any] = field(default_factory=dict)
    certainty: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    ranking: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)

    def identity_payload(self) -> dict[str, Any]:
        """Return stable identity inputs, excluding mutable result fields."""
        record_ids = sorted(str(item.get("record_id", "")) for item in self.evidence_refs)
        return {
            "schema_version": self.schema_version,
            "source_hash": canonical_hash(self.source_identity),
            "method": self.method,
            "start": round(self.start, 6),
            "end": round(self.end, 6),
            "parameters_hash": canonical_hash(self.parameters),
            "event_ids": sorted(str(item) for item in self.event_ids),
            "record_ids": record_ids,
        }

    def compute_id(self) -> str:
        """Return the deterministic candidate identifier."""
        return canonical_hash(self.identity_payload())

    def validate(self) -> ClipCandidate:
        """Raise ValueError/TypeError when the candidate is malformed or unsafe."""
        if self.schema_version != CANDIDATE_SCHEMA_VERSION or isinstance(self.schema_version, bool):
            raise ValueError("unsupported candidate schema version")
        if not isinstance(self.source_identity, dict) or not self.source_identity:
            raise ValueError("source_identity must be a non-empty object")
        if not isinstance(self.method, str) or not self.method:
            raise ValueError("method must be a non-empty string")
        if self.status not in VALID_CANDIDATE_STATUSES:
            raise ValueError("invalid candidate status")
        if not isinstance(self.parameters, dict):
            raise TypeError("parameters must be an object")

        start = _finite_float(self.start, "candidate.start")
        end = _finite_float(self.end, "candidate.end")
        if end <= start:
            raise ValueError("candidate interval must have positive length")
        if abs(_finite_float(self.duration, "candidate.duration") - (end - start)) > TIME_TOLERANCE:
            raise ValueError("candidate duration must match its interval")
        self._validate_collections()
        self._validate_serializable()
        expected_id = self.compute_id()
        if not self.candidate_id:
            self.candidate_id = expected_id
        elif self.candidate_id != expected_id:
            raise ValueError("candidate_id does not match candidate identity")
        return self

    def _validate_collections(self) -> None:
        if (
            not isinstance(self.event_ids, list)
            or not self.event_ids
            or any(not isinstance(item, str) or not item for item in self.event_ids)
        ):
            raise ValueError("event_ids must be a non-empty list of strings")
        if len(set(self.event_ids)) != len(self.event_ids):
            raise ValueError("event_ids must be unique")
        if not isinstance(self.evidence_refs, list) or any(
            not isinstance(item, dict) for item in self.evidence_refs
        ):
            raise ValueError("evidence_refs must be a list of objects")
        for reference in self.evidence_refs:
            if not isinstance(reference.get("record_id"), str) or not reference["record_id"]:
                raise ValueError("evidence reference needs a record_id")
            if reference.get("evidence_type") not in VALID_EVIDENCE_TYPES:
                raise ValueError("evidence reference has an invalid evidence_type")
            if not isinstance(reference.get("chunk_id"), str) or not reference["chunk_id"]:
                raise ValueError("evidence reference needs a chunk_id")
        if not isinstance(self.diagnostics, list) or any(not isinstance(item, str) for item in self.diagnostics):
            raise ValueError("diagnostics must be a list of strings")
        for name in ("relationships", "discovery", "support", "certainty", "quality", "ranking", "validation"):
            value = getattr(self, name)
            if not isinstance(value, dict):
                raise TypeError(f"{name} must be an object")
        level = self.certainty.get("level")
        if level is not None and level not in VALID_CERTAINTY_LEVELS:
            raise ValueError("invalid certainty level")
        validation_status = self.validation.get("status")
        if validation_status is not None and validation_status not in VALID_VALIDATION_STATUSES:
            raise ValueError("invalid validation status")

    def _validate_serializable(self) -> None:
        for name, value in (
            ("source_identity", self.source_identity),
            ("parameters", self.parameters),
            ("evidence_refs", self.evidence_refs),
            ("relationships", self.relationships),
            ("discovery", self.discovery),
            ("support", self.support),
            ("certainty", self.certainty),
            ("quality", self.quality),
            ("ranking", self.ranking),
            ("validation", self.validation),
            ("diagnostics", self.diagnostics),
        ):
            try:
                canonical_hash(value)
            except CheckpointError as exc:
                raise ValueError(f"{name} is not serializable: {exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        """Return a plain JSON-compatible candidate document."""
        return {
            "schema_version": self.schema_version,
            "candidate_id": self.candidate_id,
            "source_identity": dict(self.source_identity),
            "method": self.method,
            "status": self.status,
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "event_ids": list(self.event_ids),
            "evidence_refs": [dict(item) for item in self.evidence_refs],
            "relationships": dict(self.relationships),
            "discovery": dict(self.discovery),
            "support": dict(self.support),
            "certainty": dict(self.certainty),
            "quality": dict(self.quality),
            "ranking": dict(self.ranking),
            "validation": dict(self.validation),
            "diagnostics": list(self.diagnostics),
            "parameters": dict(self.parameters),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClipCandidate:
        """Rebuild and validate a candidate from a checkpoint-like payload."""
        try:
            start = float(data["start"])
            end = float(data["end"])
            candidate = cls(
                schema_version=int(data["schema_version"]),
                candidate_id=str(data.get("candidate_id", "")),
                source_identity=dict(data["source_identity"]),
                method=str(data["method"]),
                status=str(data["status"]),
                start=start,
                end=end,
                duration=float(data.get("duration", end - start)),
                event_ids=[str(item) for item in data["event_ids"]],
                evidence_refs=[dict(item) for item in data.get("evidence_refs", [])],
                relationships=dict(data.get("relationships", {})),
                discovery=dict(data.get("discovery", {})),
                support=dict(data.get("support", {})),
                certainty=dict(data.get("certainty", {})),
                quality=dict(data.get("quality", {})),
                ranking=dict(data.get("ranking", {})),
                validation=dict(data.get("validation", {})),
                diagnostics=[str(item) for item in data.get("diagnostics", [])],
                parameters=dict(data.get("parameters", {})),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid candidate: {exc}") from exc
        return candidate.validate()


def coerce_candidate(value: Any) -> ClipCandidate:
    """Accept a ClipCandidate or a candidate document and validate it."""
    if isinstance(value, ClipCandidate):
        return value.validate()
    if isinstance(value, Mapping):
        return ClipCandidate.from_dict(value)
    raise ValueError("candidate must be a ClipCandidate or a candidate object")


def candidate_documents(values: Sequence[Any]) -> tuple[list[ClipCandidate], list[str]]:
    """Coerce a sequence of candidates, reporting invalid entries separately."""
    candidates: list[ClipCandidate] = []
    errors: list[str] = []
    for index, value in enumerate(values):
        try:
            candidates.append(coerce_candidate(value))
        except (TypeError, ValueError) as exc:
            errors.append(f"index {index}: {str(exc)[:500]}")
    return candidates, errors
