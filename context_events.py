"""Serializable contextual event records for the Stage 4 foundation.

An event is a bounded temporal region built from Stage 3 evidence. It carries
provenance and continuity information only; it has no score, rank, clip decision
or semantic interpretation.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from timeline import finite_decimal
from timeline_checkpoint import CheckpointError, canonical_hash

CONTEXT_EVENT_SCHEMA_VERSION = 1
EVENT_METHOD = "bounded_temporal_continuity-v1"

VALID_EVENT_STATUSES = frozenset({"constructed", "uncertain", "incomplete"})
VALID_EVIDENCE_TYPES = frozenset({"audio", "visual"})
VALID_REGION_STATUSES = frozenset({"supported", "uncertain", "unavailable"})


class EventStatus(str, Enum):
    """Construction status of a bounded contextual event."""

    CONSTRUCTED = "constructed"
    UNCERTAIN = "uncertain"
    INCOMPLETE = "incomplete"


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


@dataclass
class ContextEvent:
    """One deterministic temporal event with evidence provenance."""

    schema_version: int = CONTEXT_EVENT_SCHEMA_VERSION
    event_id: str = ""
    source_identity: dict[str, Any] = field(default_factory=dict)
    method: str = EVENT_METHOD
    status: str = EventStatus.CONSTRUCTED.value
    start: float = 0.0
    end: float = 0.0
    chunk_ids: list[str] = field(default_factory=list)
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    observations: list[dict[str, Any]] = field(default_factory=list)
    continuity: dict[str, Any] = field(default_factory=dict)
    structure: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, Any] = field(default_factory=dict)
    certainty: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)

    def identity_payload(self) -> dict[str, Any]:
        """Return the stable identity inputs, excluding mutable result fields."""
        observation_ids = sorted(str(item.get("observation_id", "")) for item in self.observations)
        return {
            "schema_version": self.schema_version,
            "source_hash": canonical_hash(self.source_identity),
            "method": self.method,
            "start": round(self.start, 6),
            "end": round(self.end, 6),
            "parameters_hash": canonical_hash(self.parameters),
            "observation_ids": observation_ids,
        }

    def compute_id(self) -> str:
        """Return the deterministic event identifier."""
        return canonical_hash(self.identity_payload())

    def validate(self) -> ContextEvent:
        """Raise ValueError/TypeError if the event is malformed or unsafe."""
        if self.schema_version != CONTEXT_EVENT_SCHEMA_VERSION or isinstance(self.schema_version, bool):
            raise ValueError("unsupported context event schema version")
        if not isinstance(self.source_identity, dict) or not self.source_identity:
            raise ValueError("source_identity must be a non-empty object")
        if not isinstance(self.method, str) or not self.method:
            raise ValueError("method must be a non-empty string")
        if self.status not in VALID_EVENT_STATUSES:
            raise ValueError("invalid event status")
        if not isinstance(self.parameters, dict):
            raise TypeError("parameters must be an object")

        start = _finite_float(self.start, "event.start")
        end = _finite_float(self.end, "event.end")
        if end <= start:
            raise ValueError("event interval must have positive length")
        self._validate_collections(start, end)
        self._validate_serializable()
        expected_id = self.compute_id()
        if not self.event_id:
            self.event_id = expected_id
        elif self.event_id != expected_id:
            raise ValueError("event_id does not match event identity")
        return self

    def _validate_collections(self, start: float, end: float) -> None:
        if not isinstance(self.chunk_ids, list) or not self.chunk_ids:
            raise ValueError("chunk_ids must be a non-empty list")
        if any(not isinstance(item, str) or not item for item in self.chunk_ids):
            raise ValueError("chunk_ids must contain non-empty strings")
        if len(set(self.chunk_ids)) != len(self.chunk_ids):
            raise ValueError("chunk_ids must be unique")
        if (
            not isinstance(self.observations, list)
            or not self.observations
            or any(not isinstance(item, dict) for item in self.observations)
        ):
            raise ValueError("observations must be a non-empty list of objects")
        for observation in self.observations:
            if not isinstance(observation.get("observation_id"), str) or not observation["observation_id"]:
                raise ValueError("observation_id must be a non-empty string")
            if not isinstance(observation.get("signal"), str) or not observation["signal"]:
                raise ValueError("observation signal must be a non-empty string")
            obs_start = _finite_float(observation.get("start"), "observation.start")
            obs_end = _finite_float(observation.get("end"), "observation.end")
            if obs_end <= obs_start:
                raise ValueError("observation interval must have positive length")
            if obs_start < start - 1e-6 or obs_end > end + 1e-6:
                raise ValueError("observation must lie inside the event interval")
        if not isinstance(self.evidence_refs, list) or any(not isinstance(item, dict) for item in self.evidence_refs):
            raise ValueError("evidence_refs must be a list of objects")
        for reference in self.evidence_refs:
            if not isinstance(reference.get("record_id"), str) or not reference["record_id"]:
                raise ValueError("evidence reference needs a record_id")
            if reference.get("evidence_type") not in VALID_EVIDENCE_TYPES:
                raise ValueError("evidence reference has an invalid evidence_type")
        if not isinstance(self.diagnostics, list) or any(not isinstance(item, str) for item in self.diagnostics):
            raise ValueError("diagnostics must be a list of strings")

    def _validate_serializable(self) -> None:
        for name, value in (
            ("source_identity", self.source_identity),
            ("parameters", self.parameters),
            ("evidence_refs", self.evidence_refs),
            ("observations", self.observations),
            ("continuity", self.continuity),
            ("structure", self.structure),
            ("coverage", self.coverage),
            ("certainty", self.certainty),
            ("diagnostics", self.diagnostics),
        ):
            try:
                canonical_hash(value)
            except CheckpointError as exc:
                raise ValueError(f"{name} is not serializable: {exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        """Return a plain JSON-compatible event document."""
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "source_identity": dict(self.source_identity),
            "method": self.method,
            "status": self.status,
            "start": self.start,
            "end": self.end,
            "chunk_ids": list(self.chunk_ids),
            "evidence_refs": [dict(item) for item in self.evidence_refs],
            "observations": [dict(item) for item in self.observations],
            "continuity": dict(self.continuity),
            "structure": dict(self.structure),
            "coverage": dict(self.coverage),
            "certainty": dict(self.certainty),
            "diagnostics": list(self.diagnostics),
            "parameters": dict(self.parameters),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ContextEvent:
        """Rebuild and validate an event from a checkpoint-like payload."""
        try:
            event = cls(
                schema_version=int(data["schema_version"]),
                event_id=str(data.get("event_id", "")),
                source_identity=dict(data["source_identity"]),
                method=str(data["method"]),
                status=str(data["status"]),
                start=float(data["start"]),
                end=float(data["end"]),
                chunk_ids=[str(item) for item in data["chunk_ids"]],
                evidence_refs=[dict(item) for item in data.get("evidence_refs", [])],
                observations=[dict(item) for item in data["observations"]],
                continuity=dict(data.get("continuity", {})),
                structure=dict(data.get("structure", {})),
                coverage=dict(data.get("coverage", {})),
                certainty=dict(data.get("certainty", {})),
                diagnostics=[str(item) for item in data.get("diagnostics", [])],
                parameters=dict(data.get("parameters", {})),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid context event: {exc}") from exc
        return event.validate()
