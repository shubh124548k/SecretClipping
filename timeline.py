"""Deterministic full-timeline chunk planning for local analysis.

This module is a foundation only. It does not decode media, score content, or
change any existing endpoint. Plans are derived from duration and explicit
configuration; they are capped only by the caller-supplied ``max_chunks``
safety valve, which defaults to ``None`` (no arbitrary timeline cutoff).
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

PLAN_SCHEMA_VERSION = 1
DEFAULT_CHUNK_SECONDS = 600.0
DEFAULT_OVERLAP_SECONDS = 5.0


def finite_decimal(value: Any, name: str = "value") -> Decimal:
    """Return a finite Decimal for numeric input; bool/strings/NaN/inf are invalid."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise ValueError(f"{name} must be a finite number")  # noqa: TRY004 - public API uses ValueError for all invalid inputs
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name} must be a finite number")
    if not number.is_finite():
        raise ValueError(f"{name} must be a finite number")
    return number


def _canonical_number(number: Decimal) -> str:
    text = format(number.normalize(), "f")
    return "0" if text in ("-0", "-0.0") else text


def _plan_id(duration: Decimal, chunk_size: Decimal, overlap: Decimal) -> str:
    raw = "|".join(
        (
            f"v={PLAN_SCHEMA_VERSION}",
            f"duration={_canonical_number(duration)}",
            f"chunk_size={_canonical_number(chunk_size)}",
            f"overlap={_canonical_number(overlap)}",
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Chunk:
    """One analysis chunk plus its non-overlapping core coverage interval."""

    index: int
    chunk_id: str
    start: float
    end: float
    core_start: float
    core_end: float
    overlap_before: float
    overlap_after: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "chunk_id": self.chunk_id,
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
            "overlap_before": self.overlap_before,
            "overlap_after": self.overlap_after,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Chunk:
        return cls(
            index=int(data["index"]),
            chunk_id=str(data["chunk_id"]),
            start=float(data["start"]),
            end=float(data["end"]),
            core_start=float(data["core_start"]),
            core_end=float(data["core_end"]),
            overlap_before=float(data.get("overlap_before", 0.0)),
            overlap_after=float(data.get("overlap_after", 0.0)),
        )

    @property
    def interval(self) -> tuple[float, float]:
        return (self.start, self.end)

    @property
    def core_interval(self) -> tuple[float, float]:
        return (self.core_start, self.core_end)


@dataclass(frozen=True)
class TimelinePlan:
    """A deterministic plan covering ``[0, duration]`` without gaps."""

    duration: float
    chunk_size: float
    overlap: float
    chunks: tuple[Chunk, ...]
    plan_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PLAN_SCHEMA_VERSION,
            "duration": self.duration,
            "chunk_size": self.chunk_size,
            "overlap": self.overlap,
            "plan_id": self.plan_id,
            "chunks": [chunk.to_dict() for chunk in self.chunks],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], validate: bool = True) -> TimelinePlan:
        duration = float(data["duration"])
        chunk_size = float(data["chunk_size"])
        overlap = float(data["overlap"])
        chunks = tuple(Chunk.from_dict(item) for item in data.get("chunks", []))
        plan_id = str(data.get("plan_id") or _plan_id(
            finite_decimal(duration, "duration"),
            finite_decimal(chunk_size, "chunk_size"),
            finite_decimal(overlap, "overlap"),
        ))
        plan = cls(duration, chunk_size, overlap, chunks, plan_id)
        if validate:
            expected = plan_timeline(duration, chunk_size, overlap)
            if expected.plan_id != plan.plan_id or len(expected.chunks) != len(plan.chunks):
                raise ValueError("Timeline plan does not match its parameters")
            for actual, rebuilt in zip(plan.chunks, expected.chunks):
                if actual.to_dict() != rebuilt.to_dict():
                    raise ValueError("Timeline chunk data does not match its parameters")
        return plan

    @property
    def core_intervals(self) -> tuple[tuple[float, float], ...]:
        return tuple(chunk.core_interval for chunk in self.chunks)

    @property
    def full_intervals(self) -> tuple[tuple[float, float], ...]:
        return tuple(chunk.interval for chunk in self.chunks)


def plan_timeline(
    duration: Any,
    chunk_size: Any = DEFAULT_CHUNK_SECONDS,
    overlap: Any = DEFAULT_OVERLAP_SECONDS,
    max_chunks: int | None = None,
) -> TimelinePlan:
    """Divide ``[0, duration]`` into deterministic, contiguous chunks.

    ``chunk_size`` and ``overlap`` are planning parameters, not source
    truncation limits. ``max_chunks`` is an optional caller-controlled guard
    against pathological configurations; it is ``None`` by default.
    """
    duration_d = finite_decimal(duration, "duration")
    chunk_d = finite_decimal(chunk_size, "chunk_size")
    overlap_d = finite_decimal(overlap, "overlap")

    if duration_d <= 0:
        raise ValueError("duration must be greater than zero")
    if chunk_d <= 0:
        raise ValueError("chunk_size must be greater than zero")
    if overlap_d < 0:
        raise ValueError("overlap cannot be negative")
    if overlap_d >= chunk_d:
        raise ValueError("overlap must be smaller than chunk_size")
    if (
        max_chunks is not None
        and (isinstance(max_chunks, bool) or not isinstance(max_chunks, int) or max_chunks <= 0)
    ):
        raise ValueError("max_chunks must be a positive integer or None")

    zero = Decimal(0)
    raw: list[tuple[Decimal, Decimal]] = []
    cursor = zero
    while cursor < duration_d:
        end = min(cursor + chunk_d, duration_d)
        if end <= cursor:  # defensive: impossible with validated positive chunk_d
            raise ValueError("chunk_size produced zero progress")
        raw.append((cursor, end))
        if end >= duration_d:
            break
        remaining = duration_d - end
        if remaining <= overlap_d:
            # A new chunk would lie almost entirely inside overlap padding.
            # Extend the current chunk to the true source end instead of
            # emitting a degenerate tail chunk.
            raw[-1] = (raw[-1][0], duration_d)
            break
        cursor = end - overlap_d
        if cursor <= raw[-1][0]:  # defensive: impossible with overlap < chunk_size
            raise ValueError("overlap produced zero progress")
        if max_chunks is not None and len(raw) >= max_chunks:
            raise ValueError("timeline requires more chunks than max_chunks allows")

    previous_core_end = zero
    chunks: list[Chunk] = []
    for index, (start, end) in enumerate(raw):
        if index == len(raw) - 1:
            core_end = duration_d
        else:
            core_end = end - overlap_d
        core_start = max(previous_core_end, start)
        if core_end <= core_start:
            raise ValueError("chunk produced a zero-length core interval")
        chunk = Chunk(
            index=index,
            chunk_id=f"chunk-{index:06d}",
            start=float(start),
            end=float(end),
            core_start=float(core_start),
            core_end=float(core_end),
            overlap_before=float(core_start - start),
            overlap_after=float(end - core_end),
        )
        chunks.append(chunk)
        previous_core_end = core_end

    return TimelinePlan(
        duration=float(duration_d),
        chunk_size=float(chunk_d),
        overlap=float(overlap_d),
        chunks=tuple(chunks),
        plan_id=_plan_id(duration_d, chunk_d, overlap_d),
    )


def planned_core_seconds(plan: TimelinePlan) -> float:
    """Return planned core seconds; overlap is counted exactly once."""
    return sum(chunk.core_end - chunk.core_start for chunk in plan.chunks)


def validate_plan(plan: TimelinePlan) -> None:
    """Raise ValueError if a plan is malformed or fails to cover the source."""
    rebuilt = plan_timeline(plan.duration, plan.chunk_size, plan.overlap)
    if len(plan.chunks) != len(rebuilt.chunks) or plan.plan_id != rebuilt.plan_id:
        raise ValueError("plan does not match its parameters")
    cursor = Decimal(0)
    for chunk, expected in zip(plan.chunks, rebuilt.chunks):
        start = finite_decimal(chunk.start, "chunk.start")
        end = finite_decimal(chunk.end, "chunk.end")
        core_start = finite_decimal(chunk.core_start, "chunk.core_start")
        core_end = finite_decimal(chunk.core_end, "chunk.core_end")
        if not (zero_or_positive(start) and end > start and core_end > core_start):
            raise ValueError("chunk has invalid interval")
        if chunk.to_dict() != expected.to_dict():
            raise ValueError("chunk does not match rebuilt plan")
        if core_start != cursor:
            raise ValueError("planned core coverage has a gap or duplicate")
        cursor = core_end
    if cursor != finite_decimal(plan.duration, "duration"):
        raise ValueError("planned core coverage does not end at duration")


def zero_or_positive(value: Decimal) -> bool:
    return value >= Decimal(0)


def chunk_ids(plan: TimelinePlan) -> tuple[str, ...]:
    return tuple(chunk.chunk_id for chunk in plan.chunks)
