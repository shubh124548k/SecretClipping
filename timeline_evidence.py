"""Safe bridge from Stage 2 timeline sessions to Stage 3 evidence extractors.

This module never changes production routes or ``smart.find``. It processes one
planned chunk at a time, marks only verified evidence as completed and persists
honest retryable failures through the Stage 2 checkpoint API.
"""
from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from audio_evidence import extract_audio_evidence
from evidence import EvidenceRecord, EvidenceStatus
from timeline import Chunk
from timeline_checkpoint import TimelineSession, save_checkpoint, save_checkpoint_delta
from timeline_coverage import ChunkState, Interval
from visual_evidence import extract_visual_evidence

Extractor = Callable[[Mapping[str, Any], Chunk, dict[str, Any]], EvidenceRecord]


@dataclass
class ChunkEvidenceResult:
    """Outcome of one bounded chunk extraction attempt."""

    chunk_id: str
    status: str
    records: list[EvidenceRecord]
    errors: list[str]


def audio_extractor(
    source_identity: Mapping[str, Any],
    chunk: Chunk,
    config: dict[str, Any],
    info: Any = None,
) -> EvidenceRecord:
    """Run the audio evidence extractor with Stage 2 source identity."""
    return extract_audio_evidence(source_identity, chunk, source_identity=source_identity, parameters=config, info=info)


def visual_extractor(
    source_identity: Mapping[str, Any],
    chunk: Chunk,
    config: dict[str, Any],
    info: Any = None,
) -> EvidenceRecord:
    """Run the visual evidence extractor with Stage 2 source identity."""
    return extract_visual_evidence(source_identity, chunk, source_identity=source_identity, parameters=config, info=info)


def default_extractors() -> dict[str, Extractor]:
    """Return the independent local audio and visual evidence extractors."""
    return {"audio": audio_extractor, "visual": visual_extractor}


def _chunk_by_id(session: TimelineSession, chunk_id: str) -> Chunk:
    for chunk in session.plan.chunks:
        if chunk.chunk_id == chunk_id:
            return chunk
    raise KeyError(f"unknown chunk_id: {chunk_id}")


def extract_chunk_records(
    session: TimelineSession,
    chunk_id: str,
    extractors: Mapping[str, Extractor] | None = None,
    media_info: Any = None,
) -> tuple[list[EvidenceRecord], list[str]]:
    """Run one chunk's local extractors without mutating shared session state."""
    chunk = _chunk_by_id(session, chunk_id)
    active_extractors = dict(extractors or default_extractors())
    records: list[EvidenceRecord] = []
    errors: list[str] = []
    for name, extractor in active_extractors.items():
        try:
            try:
                accepts_info = len(inspect.signature(extractor).parameters) >= 4
            except (TypeError, ValueError):
                accepts_info = False
            record = (
                extractor(session.source_identity, chunk, dict(session.settings), media_info)
                if accepts_info
                else extractor(session.source_identity, chunk, dict(session.settings))
            )
        except Exception as exc:  # noqa: BLE001 - extractor failures must be recorded, never hidden
            errors.append(f"{name}: {exc}"[:1000])
            continue
        if not isinstance(record, EvidenceRecord):
            errors.append(f"{name}: extractor did not return an EvidenceRecord")
            continue
        try:
            record.validate()
        except (TypeError, ValueError) as exc:
            errors.append(f"{name}: invalid evidence record: {exc}"[:1000])
            continue
        records.append(record)
        if record.status == EvidenceStatus.FAILED.value:
            messages = record.errors or ["extractor reported failure without an error message"]
            errors.extend(f"{name}: {message}" for message in messages)
    return records, errors


def apply_chunk_result(
    session: TimelineSession,
    chunk_id: str,
    records: list[EvidenceRecord],
    errors: list[str],
    checkpoint_path: Any = None,
    allow_replace: bool = True,
    replace_corrupt: bool = False,
    checkpoint_base_hash: str | None = None,
) -> ChunkEvidenceResult:
    """Apply extracted evidence to coverage in deterministic chunk order."""
    if chunk_id not in session.coverage.chunks:
        raise KeyError(f"unknown chunk_id: {chunk_id}")
    chunk = _chunk_by_id(session, chunk_id)
    previous = session.coverage.chunks[chunk_id].to_dict()
    session.coverage.mark_attempted(chunk_id)
    if errors:
        session.coverage.mark_failed(chunk_id, "; ".join(errors)[:1000], retryable=True)
        outcome = "failed"
    else:
        session.coverage.mark_completed(
            chunk_id,
            verified=True,
            interval=Interval(chunk.core_start, chunk.core_end),
        )
        outcome = "completed"
    if checkpoint_path is not None:
        try:
            if checkpoint_base_hash:
                save_checkpoint_delta(
                    checkpoint_path,
                    session,
                    chunk_id,
                    checkpoint_base_hash,
                    allow_replace=allow_replace,
                )
            else:
                save_checkpoint(
                    checkpoint_path,
                    session,
                    allow_replace=allow_replace,
                    replace_corrupt=replace_corrupt,
                )
        except Exception:
            session.coverage.chunks[chunk_id] = ChunkState.from_dict(previous)
            raise
    return ChunkEvidenceResult(chunk_id=chunk_id, status=outcome, records=records, errors=errors)


def process_chunk(
    session: TimelineSession,
    chunk_id: str,
    extractors: Mapping[str, Extractor] | None = None,
    checkpoint_path: Any = None,
    allow_replace: bool = True,
    replace_corrupt: bool = False,
    media_info: Any = None,
) -> ChunkEvidenceResult:
    """Extract evidence for one chunk and reflect the truthful outcome in coverage."""
    records, errors = extract_chunk_records(session, chunk_id, extractors, media_info)
    return apply_chunk_result(session, chunk_id, records, errors, checkpoint_path, allow_replace, replace_corrupt)


def run_recovery(
    session: TimelineSession,
    extractors: Mapping[str, Extractor] | None = None,
    checkpoint_path: Any = None,
    max_chunks: int | None = None,
) -> list[ChunkEvidenceResult]:
    """Process only Stage 2 recovery work, optionally bounded by ``max_chunks``."""
    if max_chunks is not None and (
        isinstance(max_chunks, bool) or not isinstance(max_chunks, int) or max_chunks <= 0
    ):
        raise ValueError("max_chunks must be a positive integer or None")
    chunk_ids = session.recovery_work()
    if max_chunks is not None:
        chunk_ids = chunk_ids[:max_chunks]
    return [
        process_chunk(session, chunk_id, extractors=extractors, checkpoint_path=checkpoint_path)
        for chunk_id in chunk_ids
    ]
