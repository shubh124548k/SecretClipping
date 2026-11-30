"""Serializable audio/visual evidence records for the Stage 3 foundation.

Records contain measurements and events only. They carry no viral score, no
candidate decision and no rendering state. Every field is JSON-compatible so a
record can be stored beside a Stage 2 timeline checkpoint later.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from timeline import finite_decimal
from timeline_checkpoint import CheckpointError, canonical_hash

EVIDENCE_SCHEMA_VERSION = 1


class EvidenceType(str, Enum):
    AUDIO = "audio"
    VISUAL = "visual"


class EvidenceStatus(str, Enum):
    OK = "ok"
    NO_AUDIO = "no_audio"
    NO_VIDEO = "no_video"
    DEGRADED = "degraded"
    FAILED = "failed"


@dataclass
class EvidenceRecord:
    """One bounded evidence result for one chunk and one evidence type."""

    evidence_type: str
    source_identity: dict[str, Any]
    chunk_id: str
    chunk_index: int
    start: float
    end: float
    core_start: float
    core_end: float
    parameters: dict[str, Any]
    status: str
    measurements: dict[str, Any] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    schema_version: int = EVIDENCE_SCHEMA_VERSION
    record_id: str = ""

    @classmethod
    def create(
        cls,
        evidence_type: str | EvidenceType,
        source_identity: Mapping[str, Any],
        chunk: Any,
        parameters: Mapping[str, Any],
        status: str | EvidenceStatus,
        measurements: Mapping[str, Any] | None = None,
        events: list[dict[str, Any]] | None = None,
        errors: list[str] | None = None,
        elapsed_seconds: float = 0.0,
    ) -> EvidenceRecord:
        """Build a validated record from a Stage 2 chunk-like object."""
        record = cls(
            evidence_type=EvidenceType(evidence_type).value,
            source_identity=dict(source_identity),
            chunk_id=str(chunk.chunk_id),
            chunk_index=int(chunk.index),
            start=float(chunk.start),
            end=float(chunk.end),
            core_start=float(chunk.core_start),
            core_end=float(chunk.core_end),
            parameters=dict(parameters),
            status=EvidenceStatus(status).value,
            measurements=dict(measurements or {}),
            events=list(events or []),
            errors=list(errors or []),
            elapsed_seconds=float(elapsed_seconds),
        )
        return record.validate()

    def validate(self) -> EvidenceRecord:
        """Raise ValueError or TypeError when the record is malformed or not serializable."""
        if self.schema_version != EVIDENCE_SCHEMA_VERSION or isinstance(self.schema_version, bool):
            raise ValueError("unsupported evidence schema version")
        EvidenceType(str(self.evidence_type))
        EvidenceStatus(str(self.status))
        if not isinstance(self.source_identity, dict) or not self.source_identity:
            raise ValueError("source_identity must be a non-empty object")
        if not isinstance(self.parameters, dict):
            raise TypeError("parameters must be an object")
        if not isinstance(self.measurements, dict):
            raise TypeError("measurements must be an object")
        if not isinstance(self.events, list) or any(not isinstance(item, dict) for item in self.events):
            raise ValueError("events must be a list of objects")
        if not isinstance(self.errors, list) or any(not isinstance(item, str) for item in self.errors):
            raise ValueError("errors must be a list of strings")
        if not isinstance(self.chunk_id, str) or not self.chunk_id:
            raise ValueError("chunk_id must be a non-empty string")
        if isinstance(self.chunk_index, bool) or not isinstance(self.chunk_index, int) or self.chunk_index < 0:
            raise ValueError("chunk_index must be a non-negative integer")

        start = finite_decimal(self.start, "evidence.start")
        end = finite_decimal(self.end, "evidence.end")
        core_start = finite_decimal(self.core_start, "evidence.core_start")
        core_end = finite_decimal(self.core_end, "evidence.core_end")
        if end <= start or core_end <= core_start:
            raise ValueError("evidence intervals must have positive length")
        if core_start < start or core_end > end:
            raise ValueError("evidence core interval must lie inside the chunk")

        elapsed = finite_decimal(self.elapsed_seconds, "evidence.elapsed_seconds")
        if elapsed < 0:
            raise ValueError("elapsed_seconds cannot be negative")

        try:
            for name, value in (
                ("source_identity", self.source_identity),
                ("parameters", self.parameters),
                ("measurements", self.measurements),
                ("events", self.events),
                ("errors", self.errors),
            ):
                canonical_hash(value)
        except CheckpointError as exc:
            raise ValueError(f"{name} is not serializable: {exc}") from exc

        expected_id = self.compute_id()
        if not self.record_id:
            self.record_id = expected_id
        elif self.record_id != expected_id:
            raise ValueError("record_id does not match evidence identity")
        return self

    def identity_payload(self) -> dict[str, Any]:
        """Parameters that identify a repeated measurement, excluding results."""
        return {
            "schema_version": self.schema_version,
            "evidence_type": self.evidence_type,
            "source_hash": canonical_hash(self.source_identity),
            "chunk_id": self.chunk_id,
            "chunk_index": self.chunk_index,
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
            "parameters_hash": canonical_hash(self.parameters),
        }

    def compute_id(self) -> str:
        """Return a deterministic identifier for this source, chunk and config."""
        return canonical_hash(self.identity_payload())

    def to_dict(self) -> dict[str, Any]:
        """Return a plain JSON-serializable dictionary."""
        return {
            "schema_version": self.schema_version,
            "record_id": self.record_id,
            "evidence_type": self.evidence_type,
            "source_identity": dict(self.source_identity),
            "chunk_id": self.chunk_id,
            "chunk_index": self.chunk_index,
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
            "parameters": dict(self.parameters),
            "status": self.status,
            "measurements": dict(self.measurements),
            "events": [dict(item) for item in self.events],
            "errors": list(self.errors),
            "elapsed_seconds": self.elapsed_seconds,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceRecord:
        """Rebuild and validate a record from a checkpoint-like payload."""
        try:
            record = cls(
                schema_version=int(data["schema_version"]),
                record_id=str(data.get("record_id", "")),
                evidence_type=str(data["evidence_type"]),
                source_identity=dict(data["source_identity"]),
                chunk_id=str(data["chunk_id"]),
                chunk_index=int(data["chunk_index"]),
                start=float(data["start"]),
                end=float(data["end"]),
                core_start=float(data["core_start"]),
                core_end=float(data["core_end"]),
                parameters=dict(data["parameters"]),
                status=str(data["status"]),
                measurements=dict(data.get("measurements", {})),
                events=[dict(item) for item in data.get("events", [])],
                errors=[str(item) for item in data.get("errors", [])],
                elapsed_seconds=float(data.get("elapsed_seconds", 0.0)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid evidence record: {exc}") from exc
        return record.validate()
