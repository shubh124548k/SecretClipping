"""Interval coverage accounting for the full-timeline foundation.

Coverage is computed only from verified successful intervals. A chunk that was
merely attempted, or whose completion cannot be verified, never contributes to
covered seconds. Overlapping intervals are merged before lengths are summed.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import Any

import timeline
from timeline import Chunk, TimelinePlan, finite_decimal


class ChunkStatus(str, Enum):
    PLANNED = "planned"
    ATTEMPTED = "attempted"
    COMPLETED = "completed"
    UNVERIFIED = "unverified"
    FAILED = "failed"
    RETRYABLE = "retryable"
    CANCELED = "canceled"


@dataclass(frozen=True)
class Interval:
    start: float
    end: float

    def __post_init__(self) -> None:
        start = finite_decimal(self.start, "interval.start")
        end = finite_decimal(self.end, "interval.end")
        if end <= start:
            raise ValueError("interval end must be after start")

    @property
    def decimals(self) -> tuple[Decimal, Decimal]:
        return finite_decimal(self.start, "interval.start"), finite_decimal(self.end, "interval.end")

    @property
    def length(self) -> float:
        start, end = self.decimals
        return float(end - start)

    def to_dict(self) -> dict[str, float]:
        return {"start": self.start, "end": self.end}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Interval:
        return cls(float(data["start"]), float(data["end"]))


def _interval(start: Decimal, end: Decimal) -> Interval:
    if end <= start:
        raise ValueError("interval end must be after start")
    return Interval(float(start), float(end))


def merge_intervals(intervals: Iterable[Interval]) -> list[Interval]:
    """Return sorted, non-overlapping intervals; touching intervals are merged."""
    items = sorted((item.decimals for item in intervals), key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[Decimal, Decimal]] = []
    for start, end in items:
        if end <= start:
            continue
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
        elif end > merged[-1][1]:
            merged[-1] = (merged[-1][0], end)
    return [_interval(start, end) for start, end in merged]


def total_seconds(intervals: Iterable[Interval]) -> float:
    merged = merge_intervals(intervals)
    return float(sum((end - start for start, end in (item.decimals for item in merged)), Decimal(0)))


def subtract_intervals(base: Iterable[Interval], cuts: Iterable[Interval]) -> list[Interval]:
    """Return ``base - cuts`` using merged, positive-length intervals."""
    base_merged = merge_intervals(base)
    cut_merged = merge_intervals(cuts)
    result: list[Interval] = []
    for base_item in base_merged:
        start, end = base_item.decimals
        cursor = start
        for cut in cut_merged:
            cut_start, cut_end = cut.decimals
            if cut_end <= cursor:
                continue
            if cut_start >= end:
                break
            if cut_start > cursor:
                result.append(_interval(cursor, min(cut_start, end)))
            cursor = max(cursor, cut_end)
            if cursor >= end:
                break
        if cursor < end:
            result.append(_interval(cursor, end))
    return merge_intervals(result)


def interval_intersections(left: Iterable[Interval], right: Iterable[Interval]) -> list[Interval]:
    """Return positive-length intersections between two interval collections.

    The union of all pairwise intersections is exactly the intersection of the
    two merged interval unions. A linear sweep over the merged unions avoids the
    previous pairwise scan without changing the returned intervals.
    """
    left_merged = merge_intervals(left)
    right_merged = merge_intervals(right)
    output: list[Interval] = []
    left_index = 0
    right_index = 0
    while left_index < len(left_merged) and right_index < len(right_merged):
        left_start, left_end = left_merged[left_index].decimals
        right_start, right_end = right_merged[right_index].decimals
        start = max(left_start, right_start)
        end = min(left_end, right_end)
        if end > start:
            output.append(_interval(start, end))
        if left_end < right_end:
            left_index += 1
        else:
            right_index += 1
    return output


@dataclass
class ChunkState:
    index: int
    chunk_id: str
    start: float
    end: float
    core_start: float
    core_end: float
    status: ChunkStatus = ChunkStatus.PLANNED
    attempts: int = 0
    retries: int = 0
    last_error: str | None = None
    updated_at: float | None = None
    success_interval: Interval | None = None

    @property
    def core_interval(self) -> Interval:
        return Interval(self.core_start, self.core_end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "chunk_id": self.chunk_id,
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
            "status": self.status.value,
            "attempts": self.attempts,
            "retries": self.retries,
            "last_error": self.last_error,
            "updated_at": self.updated_at,
            "success_interval": self.success_interval.to_dict() if self.success_interval else None,
        }

    @classmethod
    def from_chunk(cls, chunk: Chunk) -> ChunkState:
        return cls(
            index=chunk.index,
            chunk_id=chunk.chunk_id,
            start=chunk.start,
            end=chunk.end,
            core_start=chunk.core_start,
            core_end=chunk.core_end,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChunkState:
        try:
            status = ChunkStatus(str(data.get("status", ChunkStatus.PLANNED.value)))
        except ValueError as exc:
            raise ValueError(f"unknown chunk status: {data.get('status')}") from exc
        raw_success = data.get("success_interval")
        success = Interval.from_dict(raw_success) if isinstance(raw_success, dict) else None
        return cls(
            index=int(data["index"]),
            chunk_id=str(data["chunk_id"]),
            start=float(data["start"]),
            end=float(data["end"]),
            core_start=float(data["core_start"]),
            core_end=float(data["core_end"]),
            status=status,
            attempts=int(data.get("attempts", 0)),
            retries=int(data.get("retries", 0)),
            last_error=str(data["last_error"]) if data.get("last_error") is not None else None,
            updated_at=float(data["updated_at"]) if data.get("updated_at") is not None else None,
            success_interval=success,
        )


class CoverageTracker:
    """Tracks planned, attempted, verified, failed and retryable chunks."""

    def __init__(self, plan: TimelinePlan):
        timeline.validate_plan(plan)
        self.plan = plan
        self.chunks: dict[str, ChunkState] = {
            chunk.chunk_id: ChunkState.from_chunk(chunk) for chunk in plan.chunks
        }

    @classmethod
    def from_plan(cls, plan: TimelinePlan) -> CoverageTracker:
        return cls(plan)

    def _state(self, chunk_id: str) -> ChunkState:
        try:
            return self.chunks[str(chunk_id)]
        except KeyError as exc:
            raise KeyError(f"unknown chunk_id: {chunk_id}") from exc

    @staticmethod
    def _now() -> float:
        import time
        return time.time()

    def mark_attempted(self, chunk_id: str) -> ChunkState:
        state = self._state(chunk_id)
        state.attempts += 1
        state.status = ChunkStatus.ATTEMPTED
        state.last_error = None
        state.success_interval = None
        state.updated_at = self._now()
        return state

    def mark_completed(
        self,
        chunk_id: str,
        verified: bool = True,
        interval: Interval | None = None,
        error: str | None = None,
    ) -> ChunkState:
        state = self._state(chunk_id)
        if state.attempts == 0:
            state.attempts = 1
        state.updated_at = self._now()
        if not verified:
            state.status = ChunkStatus.UNVERIFIED
            state.success_interval = None
            state.last_error = str(error) if error else "completion could not be verified"
            return state
        chosen = interval or state.core_interval
        start, end = chosen.decimals
        chunk_start, chunk_end = finite_decimal(state.start, "chunk.start"), finite_decimal(state.end, "chunk.end")
        if start < chunk_start or end > chunk_end:
            raise ValueError("verified interval must be inside the chunk")
        state.status = ChunkStatus.COMPLETED
        state.success_interval = chosen
        state.last_error = None
        return state

    def mark_failed(self, chunk_id: str, error: str = "", retryable: bool = True) -> ChunkState:
        state = self._state(chunk_id)
        if state.attempts == 0:
            state.attempts = 1
        state.status = ChunkStatus.RETRYABLE if retryable else ChunkStatus.FAILED
        state.success_interval = None
        state.last_error = str(error)[:1000] or "chunk failed"
        state.updated_at = self._now()
        return state

    def cancel_chunk(self, chunk_id: str, reason: str = "") -> ChunkState:
        state = self._state(chunk_id)
        state.status = ChunkStatus.CANCELED
        state.success_interval = None
        state.last_error = str(reason)[:1000] or "chunk canceled"
        state.updated_at = self._now()
        return state

    def retry_chunk(self, chunk_id: str) -> ChunkState:
        state = self._state(chunk_id)
        retryable_states = {
            ChunkStatus.FAILED,
            ChunkStatus.RETRYABLE,
            ChunkStatus.UNVERIFIED,
            ChunkStatus.CANCELED,
        }
        if state.status not in retryable_states:
            raise ValueError(f"chunk {chunk_id} is not retryable from status {state.status.value}")
        state.retries += 1
        state.status = ChunkStatus.PLANNED
        state.success_interval = None
        state.last_error = None
        state.updated_at = self._now()
        return state

    def retry_all(self, include_hard_failures: bool = False) -> list[str]:
        statuses = {ChunkStatus.RETRYABLE, ChunkStatus.UNVERIFIED, ChunkStatus.CANCELED}
        if include_hard_failures:
            statuses.add(ChunkStatus.FAILED)
        retried: list[str] = []
        for state in self.chunks.values():
            if state.status in statuses:
                self.retry_chunk(state.chunk_id)
                retried.append(state.chunk_id)
        return retried

    def chunks_with_status(self, status: ChunkStatus) -> list[ChunkState]:
        return [state for state in self.chunks.values() if state.status == status]

    def planned_intervals(self) -> list[Interval]:
        return [Interval(chunk.start, chunk.end) for chunk in self.plan.chunks]

    def planned_core_intervals(self) -> list[Interval]:
        return [Interval(chunk.core_start, chunk.core_end) for chunk in self.plan.chunks]

    def attempted_intervals(self) -> list[Interval]:
        return [state.core_interval for state in self.chunks.values() if state.attempts > 0]

    def completed_intervals(self) -> list[Interval]:
        intervals = [
            state.success_interval
            for state in self.chunks.values()
            if state.status == ChunkStatus.COMPLETED and state.success_interval is not None
        ]
        return merge_intervals(item for item in intervals if item is not None)

    def pending_intervals(self) -> list[Interval]:
        return self._core_intervals_for({ChunkStatus.PLANNED})

    def failed_intervals(self) -> list[Interval]:
        return self._core_intervals_for({ChunkStatus.FAILED, ChunkStatus.RETRYABLE})

    def hard_failed_intervals(self) -> list[Interval]:
        return self._core_intervals_for({ChunkStatus.FAILED})

    def retryable_intervals(self) -> list[Interval]:
        return self._core_intervals_for({ChunkStatus.RETRYABLE})

    def unverified_intervals(self) -> list[Interval]:
        return self._core_intervals_for({ChunkStatus.UNVERIFIED})

    def canceled_intervals(self) -> list[Interval]:
        return self._core_intervals_for({ChunkStatus.CANCELED})

    def _core_intervals_for(self, statuses: set) -> list[Interval]:
        return [state.core_interval for state in self.chunks.values() if state.status in statuses]

    def source_interval(self) -> Interval:
        return Interval(0.0, self.plan.duration)

    def uncovered_intervals(self) -> list[Interval]:
        return subtract_intervals([self.source_interval()], self.completed_intervals())

    def overlapping_intervals(self) -> list[Interval]:
        """Planned overlap regions (informational, not double-counted)."""
        planned = self.planned_intervals()
        return interval_intersections(planned[:-1], planned[1:])

    def overlapping_success_intervals(self) -> list[Interval]:
        """Any overlapping raw verified intervals; should be empty for core intervals."""
        raw = [
            state.success_interval
            for state in self.chunks.values()
            if state.status == ChunkStatus.COMPLETED and state.success_interval is not None
        ]
        found: list[Interval] = []
        for index, left in enumerate(raw):
            left_start, left_end = left.decimals
            for right in raw[index + 1:]:
                right_start, right_end = right.decimals
                start = max(left_start, right_start)
                end = min(left_end, right_end)
                if end > start:
                    found.append(_interval(start, end))
        return merge_intervals(found)

    def completion_status(self) -> dict[str, Any]:
        gaps = self.uncovered_intervals()
        covered = self.completed_intervals()
        covered_seconds = total_seconds(covered)
        gap_seconds = total_seconds(gaps)
        all_completed = all(state.status == ChunkStatus.COMPLETED for state in self.chunks.values())
        if all_completed and not gaps and gap_seconds == 0:
            status = "complete"
        elif gaps or gap_seconds > 0:
            status = "incomplete"
        else:
            status = "unverified"
        return {
            "status": status,
            "complete": status == "complete",
            "total_seconds": self.plan.duration,
            "covered_seconds": covered_seconds,
            "gap_seconds": gap_seconds,
            "coverage_ratio": (covered_seconds / self.plan.duration) if self.plan.duration else 0.0,
            "gaps": [item.to_dict() for item in gaps],
            "planned_core_seconds": timeline.planned_core_seconds(self.plan),
        }

    def progress(self) -> dict[str, Any]:
        summary = self.completion_status()
        return {
            **summary,
            "planned_chunks": len(self.chunks),
            "attempted_chunks": sum(1 for state in self.chunks.values() if state.attempts > 0),
            "completed_chunks": len(self.chunks_with_status(ChunkStatus.COMPLETED)),
            "pending_chunks": len(self.chunks_with_status(ChunkStatus.PLANNED)),
            "attempted_only_chunks": len(self.chunks_with_status(ChunkStatus.ATTEMPTED)),
            "unverified_chunks": len(self.chunks_with_status(ChunkStatus.UNVERIFIED)),
            "failed_chunks": len(self.chunks_with_status(ChunkStatus.FAILED)),
            "retryable_chunks": len(self.chunks_with_status(ChunkStatus.RETRYABLE)),
            "canceled_chunks": len(self.chunks_with_status(ChunkStatus.CANCELED)),
            "overlap_regions": len(self.overlapping_intervals()),
        }

    def recovery_work(self) -> list[str]:
        """Chunk IDs safe to run next; completed chunks are never returned."""
        ready = {ChunkStatus.PLANNED, ChunkStatus.RETRYABLE, ChunkStatus.UNVERIFIED, ChunkStatus.CANCELED}
        return [state.chunk_id for state in self.chunks.values() if state.status in ready]

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "chunks": {chunk_id: state.to_dict() for chunk_id, state in self.chunks.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CoverageTracker:
        plan = TimelinePlan.from_dict(data["plan"], validate=True)
        tracker = cls(plan)
        raw_chunks = data.get("chunks", {})
        if not isinstance(raw_chunks, dict) or set(raw_chunks) != set(tracker.chunks):
            raise ValueError("coverage chunk set does not match plan")
        for chunk_id, raw_state in raw_chunks.items():
            state = ChunkState.from_dict(raw_state)
            expected = tracker.chunks[chunk_id]
            if (state.index, state.start, state.end, state.core_start, state.core_end) != (
                expected.index,
                expected.start,
                expected.end,
                expected.core_start,
                expected.core_end,
            ):
                raise ValueError(f"coverage chunk {chunk_id} does not match plan")
            if state.attempts < 0 or state.retries < 0:
                raise ValueError(f"coverage chunk {chunk_id} has invalid counters")
            if state.status == ChunkStatus.COMPLETED and state.success_interval is None:
                raise ValueError(f"completed chunk {chunk_id} has no verified interval")
            if state.status != ChunkStatus.COMPLETED and state.success_interval is not None:
                raise ValueError(f"non-completed chunk {chunk_id} has a verified interval")
            tracker.chunks[chunk_id] = state
        return tracker
