"""Deterministic candidate discovery from Stage 4 contextual events.

Discovery emits bounded source-relative windows for every usable event, plus
honest context and combination windows where verified evidence supports them.
It has no candidate-count cap, no semantic classifier and no clip decision.
"""
from __future__ import annotations

import itertools
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from candidate_models import (
    DISCOVERY_METHOD,
    CandidateStatus,
    ClipCandidate,
)
from context_events import ContextEvent
from timeline import finite_decimal
from timeline_checkpoint import canonical_hash

POSITIVE_RECORD_STATUSES = frozenset({"ok", "degraded"})
TIME_TOLERANCE = 1e-6


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def _round_time(value: float) -> float:
    return round(value, 6)


def coerce_event(value: Any) -> ContextEvent:
    """Accept a ContextEvent or an event document and validate it."""
    if isinstance(value, ContextEvent):
        return value.validate()
    if isinstance(value, Mapping):
        return ContextEvent.from_dict(value)
    raise ValueError("event must be a ContextEvent or an event object")


@dataclass
class DiscoveryConfig:
    """Justified, bounded parameters for context and combination windows."""

    context_seconds: float = 1.0
    max_context_seconds: float = 2.0
    combination_gap: float = 1.5
    max_candidate_seconds: float = 30.0
    min_candidate_seconds: float = 0.25
    time_tolerance: float = 0.001

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> DiscoveryConfig:
        """Build and validate configuration from an optional mapping."""
        values = dict(data or {})
        try:
            config = cls(
                context_seconds=float(values.get("context_seconds", cls.context_seconds)),
                max_context_seconds=float(values.get("max_context_seconds", cls.max_context_seconds)),
                combination_gap=float(values.get("combination_gap", cls.combination_gap)),
                max_candidate_seconds=float(values.get("max_candidate_seconds", cls.max_candidate_seconds)),
                min_candidate_seconds=float(values.get("min_candidate_seconds", cls.min_candidate_seconds)),
                time_tolerance=float(values.get("time_tolerance", cls.time_tolerance)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid discovery configuration: {exc}") from exc
        return config.validated()

    def validated(self) -> DiscoveryConfig:
        """Raise ValueError when a parameter is unsafe."""
        context = _finite_float(self.context_seconds, "context_seconds")
        maximum = _finite_float(self.max_context_seconds, "max_context_seconds")
        gap = _finite_float(self.combination_gap, "combination_gap")
        candidate_maximum = _finite_float(self.max_candidate_seconds, "max_candidate_seconds")
        minimum = _finite_float(self.min_candidate_seconds, "min_candidate_seconds")
        tolerance = _finite_float(self.time_tolerance, "time_tolerance")
        if any(value < 0 for value in (context, maximum, gap, minimum, tolerance)):
            raise ValueError("discovery parameters cannot be negative")
        if candidate_maximum <= 0 or maximum < context:
            raise ValueError("invalid discovery bounds")
        self.context_seconds = context
        self.max_context_seconds = maximum
        self.combination_gap = gap
        self.max_candidate_seconds = candidate_maximum
        self.min_candidate_seconds = minimum
        self.time_tolerance = tolerance
        return self

    def to_dict(self) -> dict[str, float]:
        """Return a plain parameter document."""
        return {
            "context_seconds": self.context_seconds,
            "max_context_seconds": self.max_context_seconds,
            "combination_gap": self.combination_gap,
            "max_candidate_seconds": self.max_candidate_seconds,
            "min_candidate_seconds": self.min_candidate_seconds,
            "time_tolerance": self.time_tolerance,
        }


@dataclass
class DiscoveryResult:
    """Deterministic discovery outcome with full diagnostics."""

    candidates: list[ClipCandidate] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    event_count: int = 0
    core_windows: int = 0
    context_windows: int = 0
    combination_windows: int = 0
    duplicate_windows_dropped: int = 0
    cancelled: bool = False

    @staticmethod
    def count_by_basis(candidates: Iterable[ClipCandidate]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for candidate in candidates:
            basis = str(candidate.discovery.get("basis", "unknown"))
            counts[basis] = counts.get(basis, 0) + 1
        return counts

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable discovery result."""
        return {
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "diagnostics": list(self.diagnostics),
            "event_count": self.event_count,
            "core_windows": self.core_windows,
            "context_windows": self.context_windows,
            "combination_windows": self.combination_windows,
            "duplicate_windows_dropped": self.duplicate_windows_dropped,
            "cancelled": self.cancelled,
        }


def _document_intervals(values: Any, name: str) -> list[tuple[float, float]]:
    if not isinstance(values, list):
        return []
    intervals: list[tuple[float, float]] = []
    for item in values:
        if not isinstance(item, Mapping):
            continue
        try:
            start = _finite_float(item.get("start"), name)
            end = _finite_float(item.get("end"), name)
        except (TypeError, ValueError):
            continue
        if end > start:
            intervals.append((start, end))
    return intervals


def _coverage_facts(event: ContextEvent) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    coverage = event.coverage if isinstance(event.coverage, Mapping) else {}
    verified = _document_intervals(coverage.get("verified_intervals", []), "verified")
    gaps = _document_intervals(coverage.get("gaps", []), "gap")
    return verified, gaps


def _covering_interval(
    intervals: Sequence[tuple[float, float]],
    boundary: float,
) -> tuple[float, float] | None:
    matches = [item for item in intervals if item[0] <= boundary + TIME_TOLERANCE <= item[1] + TIME_TOLERANCE]
    return min(matches, key=lambda item: (item[0], item[1])) if matches else None


def _side_context(
    event: ContextEvent,
    side: str,
    config: DiscoveryConfig,
    verified: Sequence[tuple[float, float]],
    gaps: Sequence[tuple[float, float]],
) -> dict[str, Any]:
    boundary = event.start if side == "before" else event.end
    desired = min(config.context_seconds, config.max_context_seconds)
    covering = _covering_interval(verified, boundary)
    if covering is None:
        return {
            "side": side,
            "start": _round_time(boundary),
            "end": _round_time(boundary),
            "status": "unavailable",
            "reason": "no verified coverage at the event boundary",
        }
    proposed_start = max(boundary - desired, covering[0]) if side == "before" else boundary
    proposed_end = boundary if side == "before" else min(boundary + desired, covering[1])
    for gap_start, gap_end in gaps:
        if side == "before" and gap_start < proposed_end and gap_end > proposed_start:
            proposed_start = gap_end
        elif side == "after" and gap_start < proposed_end and gap_end > proposed_start:
            proposed_end = gap_start
    if proposed_end - proposed_start <= config.time_tolerance:
        return {
            "side": side,
            "start": _round_time(boundary),
            "end": _round_time(boundary),
            "status": "unavailable",
            "reason": "verified context blocked by a coverage gap",
        }
    truncated = (
        proposed_start > boundary - desired + TIME_TOLERANCE
        if side == "before"
        else proposed_end < boundary + desired - TIME_TOLERANCE
    )
    return {
        "side": side,
        "start": _round_time(proposed_start),
        "end": _round_time(proposed_end),
        "status": "uncertain" if truncated else "supported",
        "reason": "verified interval inside coverage boundary" if not truncated else "context truncated at a coverage boundary",
        "basis": "stage2_verified_intervals",
    }


def _has_gap_between(gaps: Sequence[tuple[float, float]], start: float, end: float) -> bool:
    return any(gap_start < end and gap_end > start for gap_start, gap_end in gaps)


def _evidence_refs(event: ContextEvent, diagnostics: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    refs: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    if not isinstance(event.evidence_refs, list):
        return refs, rejected
    for reference in event.evidence_refs:
        if not isinstance(reference, Mapping):
            continue
        record_id = str(reference.get("record_id", ""))
        if not record_id:
            continue
        status = str(reference.get("status", "unknown"))
        positive = status in POSITIVE_RECORD_STATUSES
        item = {
            "record_id": record_id,
            "evidence_type": str(reference.get("evidence_type", "")),
            "chunk_id": str(reference.get("chunk_id", "")),
            "status": status,
            "positive": positive,
        }
        refs.append(item)
        if not positive:
            rejected.append(item)
            diagnostics.append(f"{event.event_id}: {record_id} is {status}; not treated as positive evidence")
    refs.sort(key=lambda item: (item["record_id"], item["evidence_type"]))
    return refs, rejected


def _event_summary(
    event: ContextEvent,
    refs: Sequence[dict[str, Any]],
    rejected: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    observations = event.observations if isinstance(event.observations, list) else []
    signals = sorted({str(item.get("signal", "")) for item in observations if isinstance(item, Mapping)})
    strengths: dict[str, float] = {}
    for item in observations:
        if not isinstance(item, Mapping):
            continue
        signal = str(item.get("signal", ""))
        strength = item.get("strength")
        if not signal or strength is None:
            continue
        try:
            number = _finite_float(strength, "observation.strength")
        except (TypeError, ValueError):
            continue
        if signal not in strengths or number > strengths[signal]:
            strengths[signal] = number
    structure = event.structure if isinstance(event.structure, Mapping) else {}
    continuity = event.continuity if isinstance(event.continuity, Mapping) else {}
    coverage = event.coverage if isinstance(event.coverage, Mapping) else {}
    certainty = event.certainty if isinstance(event.certainty, Mapping) else {}
    return {
        "event_id": event.event_id,
        "status": event.status,
        "start": _round_time(event.start),
        "end": _round_time(event.end),
        "signals": signals,
        "max_strengths": strengths,
        "evidence_types": sorted({item["evidence_type"] for item in refs if item["positive"]}),
        "non_positive_refs": [item["record_id"] for item in rejected],
        "structure": {
            name: str(structure.get(name, {}).get("status", "unavailable")) if isinstance(structure.get(name), Mapping) else "unavailable"
            for name in ("buildup", "core", "aftermath")
        },
        "continuity": {
            "cross_chunk": bool(continuity.get("cross_chunk", False)),
            "chunk_order": [str(item) for item in continuity.get("chunk_order", [])] if isinstance(continuity.get("chunk_order"), list) else [],
            "links": len(continuity.get("links", [])) if isinstance(continuity.get("links"), list) else 0,
            "merged_fragments": continuity.get("merged_fragments", 0),
        },
        "coverage": {
            "status": str(coverage.get("status", "unknown")),
            "failed_chunks": [str(item) for item in coverage.get("failed_chunks", [])] if isinstance(coverage.get("failed_chunks"), list) else [],
            "missing_chunks": [str(item) for item in coverage.get("missing_chunks", [])] if isinstance(coverage.get("missing_chunks"), list) else [],
        },
        "certainty_level": str(certainty.get("level", "single_signal")),
    }


def _candidate_status(event: ContextEvent, refs: Sequence[dict[str, Any]], summary: Mapping[str, Any]) -> str:
    if event.status == "incomplete" or summary["coverage"]["status"] == "incomplete":
        return CandidateStatus.INCOMPLETE.value
    if event.status == "uncertain" or not any(item["positive"] for item in refs):
        return CandidateStatus.UNCERTAIN.value
    return CandidateStatus.DISCOVERED.value


def _certainty(
    event: ContextEvent,
    refs: Sequence[dict[str, Any]],
    summary: Mapping[str, Any],
) -> dict[str, Any]:
    reasons: list[str] = []
    level = str(event.certainty.get("level", "single_signal")) if isinstance(event.certainty, Mapping) else "single_signal"
    if summary["coverage"]["status"] == "incomplete":
        level = "incomplete"
        reasons.append("coverage is incomplete around this event")
    if not any(item["positive"] for item in refs):
        level = "weak"
        reasons.append("no positive audio or visual evidence records")
    if level not in {"multi_signal", "single_signal", "weak", "incomplete"}:
        level = "weak"
        reasons.append("event certainty level was not recognised")
    if "degraded" in {item["status"] for item in refs}:
        reasons.append("one or more evidence records are degraded")
    return {
        "level": level,
        "signals": summary["evidence_types"],
        "reasons": reasons,
        "meaning": "evidence modality, strength and coverage only; not semantic confidence",
    }


def _relationships(events: Sequence[ContextEvent]) -> dict[str, Any]:
    chunk_ids = sorted({str(item) for event in events for item in event.chunk_ids})
    indices = {event.event_id: index for index, event in enumerate(events)}
    adjacent = [
        {"from_event": left.event_id, "to_event": right.event_id}
        for left, right in itertools.pairwise(events)
    ]
    reported_cross_chunk = any(
        bool(event.continuity.get("cross_chunk", False))
        for event in events
        if isinstance(event.continuity, Mapping)
    )
    return {
        "basis": "stage4_event_continuity",
        "event_ids": [event.event_id for event in events],
        "sequence_positions": indices,
        "chunk_ids": chunk_ids,
        "cross_chunk": len(chunk_ids) > 1 or reported_cross_chunk,
        "adjacent_events": adjacent,
    }


def _make_candidate(
    events: Sequence[ContextEvent],
    start: float,
    end: float,
    basis: str,
    reason: str,
    summaries: Sequence[dict[str, Any]],
    refs: Sequence[dict[str, Any]],
    certainty: Mapping[str, Any],
    config: DiscoveryConfig,
    identity: Mapping[str, Any],
    context_before: Mapping[str, Any] | None = None,
    context_after: Mapping[str, Any] | None = None,
) -> ClipCandidate | None:
    start = _round_time(start)
    end = _round_time(end)
    if end - start + TIME_TOLERANCE < config.min_candidate_seconds:
        return None
    if end - start > config.max_candidate_seconds + TIME_TOLERANCE:
        return None
    discovery: dict[str, Any] = {
        "method": DISCOVERY_METHOD,
        "basis": basis,
        "reason": reason,
        "context_before": dict(context_before or {}),
        "context_after": dict(context_after or {}),
        "combined_event_ids": [event.event_id for event in events],
    }
    candidate = ClipCandidate(
        source_identity=dict(identity),
        status=CandidateStatus.DISCOVERED.value,
        start=start,
        end=end,
        duration=_round_time(end - start),
        event_ids=sorted(event.event_id for event in events),
        evidence_refs=[dict(item) for item in refs],
        relationships=_relationships(events),
        discovery=discovery,
        support={
            "events": [dict(item) for item in summaries],
            "positive_evidence_count": sum(1 for item in refs if item["positive"]),
            "non_positive_evidence_count": sum(1 for item in refs if not item["positive"]),
        },
        certainty=dict(certainty),
        validation={"status": "valid", "checks": ["interval", "duration", "event_ids", "evidence_refs"]},
        diagnostics=[],
        parameters=config.to_dict(),
    )
    candidate.status = _candidate_status(events[0], refs, summaries[0])
    return candidate.validate()


def discover_candidates(
    events: Iterable[Any],
    *,
    config: Mapping[str, Any] | None = None,
    source_identity: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> DiscoveryResult:
    """Discover bounded candidate windows from every usable contextual event."""
    settings = DiscoveryConfig.from_mapping(config)
    diagnostics: list[str] = []
    usable: list[ContextEvent] = []
    cancelled = False
    identity = dict(source_identity or {})
    identity_hash = canonical_hash(identity) if identity else ""
    for index, raw in enumerate(events):
        if cancel is not None and cancel():
            diagnostics.append(f"cancelled while reading events after {index} input(s)")
            cancelled = True
            break
        try:
            event = coerce_event(raw)
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid event at index {index}: {str(exc)[:500]}")
            continue
        event_hash = canonical_hash(event.source_identity)
        if not identity:
            identity = dict(event.source_identity)
            identity_hash = event_hash
        elif event_hash != identity_hash:
            diagnostics.append(f"{event.event_id}: skipped event from a different source")
            continue
        usable.append(event)
    if not usable:
        diagnostics.append("no usable contextual events; no candidates discovered")
        return DiscoveryResult(diagnostics=diagnostics, event_count=0)

    usable.sort(key=lambda item: (item.start, item.end, item.event_id))
    derived: dict[str, tuple[Any, Any, Any, Any, Any, Any]] = {}

    def facts_for(event: ContextEvent, messages: list[str]):
        cached = derived.get(event.event_id)
        if cached is None:
            refs, rejected = _evidence_refs(event, messages)
            summary = _event_summary(event, refs, rejected)
            certainty = _certainty(event, refs, summary)
            verified, gaps = _coverage_facts(event)
            cached = (refs, rejected, summary, certainty, verified, gaps)
            derived[event.event_id] = cached
        return cached

    drafted: list[ClipCandidate] = []
    for index, event in enumerate(usable):
        if cancel is not None and cancel():
            diagnostics.append(f"cancelled after drafting candidates for {index} of {len(usable)} events")
            break
        refs, rejected, summary, certainty, verified, gaps = facts_for(event, diagnostics)
        before = _side_context(event, "before", settings, verified, gaps)
        after = _side_context(event, "after", settings, verified, gaps)

        core = _make_candidate(
            [event],
            event.start,
            event.end,
            "core",
            "bounded Stage 4 event interval",
            [summary],
            refs,
            certainty,
            settings,
            identity,
        )
        if core is not None:
            drafted.append(core)
            if before["status"] == "unavailable" and after["status"] == "unavailable":
                diagnostics.append(f"{event.event_id}: context unavailable; emitted core window only")
        else:
            diagnostics.append(f"{event.event_id}: core interval too short; no core candidate")

        if before["status"] != "unavailable" or after["status"] != "unavailable":
            context = _make_candidate(
                [event],
                min(event.start, before["start"]),
                max(event.end, after["end"]),
                "context",
                "verified context added before or after the bounded event",
                [summary],
                refs,
                certainty,
                settings,
                identity,
                before,
                after,
            )
            if context is not None:
                drafted.append(context)
            else:
                diagnostics.append(f"{event.event_id}: context window exceeded configured bounds")
        else:
            diagnostics.append(f"{event.event_id}: no verified context; no context window emitted")

    runs: list[list[ContextEvent]] = []
    current: list[ContextEvent] = []
    coverage_cache: dict[str, tuple[list[tuple[float, float]], list[tuple[float, float]]]] = {}
    for event in usable:
        verified, gaps = facts_for(event, [])[4], facts_for(event, [])[5]
        coverage_cache[event.event_id] = (verified, gaps)
        if current:
            previous = current[-1]
            gap_ok = event.start - previous.end <= settings.combination_gap
            gaps_ok = not _has_gap_between(coverage_cache[previous.event_id][1], previous.end, event.start)
            if not gap_ok or not gaps_ok:
                runs.append(current)
                current = []
        current.append(event)
    if current:
        runs.append(current)

    bounded_runs: list[list[ContextEvent]] = []
    for run in runs:
        cursor = 0
        while cursor < len(run):
            subrun = [run[cursor]]
            index = cursor + 1
            while (
                index < len(run)
                and run[index].end - subrun[0].start <= settings.max_candidate_seconds + TIME_TOLERANCE
            ):
                subrun.append(run[index])
                index += 1
            bounded_runs.append(subrun)
            cursor = index

    for run in bounded_runs:
        if len(run) < 2:
            continue
        if cancel is not None and cancel():
            diagnostics.append("cancelled before emitting combination windows")
            break
        summaries: list[dict[str, Any]] = []
        refs: list[dict[str, Any]] = []
        seen_refs: set[str] = set()
        for event in run:
            event_refs, rejected, summary = facts_for(event, [])[:3]
            summaries.append(summary)
            for item in event_refs:
                if item["record_id"] in seen_refs:
                    continue
                seen_refs.add(item["record_id"])
                refs.append(item)
        merged_certainty = _certainty(run[0], refs, summaries[0])
        types = sorted({item["evidence_type"] for item in refs if item["positive"]})
        if len(types) > 1 and merged_certainty["level"] == "single_signal":
            merged_certainty["level"] = "multi_signal"
        combined = _make_candidate(
            run,
            run[0].start,
            run[-1].end,
            "combination",
            f"connected sequence of {len(run)} temporally proximate events",
            summaries,
            refs,
            merged_certainty,
            settings,
            identity,
        )
        if combined is not None:
            drafted.append(combined)

    drafted.sort(key=lambda item: (item.start, item.end, item.discovery["basis"], item.candidate_id))
    deduplicated: list[ClipCandidate] = []
    seen: set[tuple[float, float, tuple[str, ...], str]] = set()
    duplicates = 0
    for candidate in drafted:
        key = (
            candidate.start,
            candidate.end,
            tuple(candidate.event_ids),
            str(candidate.discovery["basis"]),
        )
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        deduplicated.append(candidate)
    if duplicates:
        diagnostics.append(f"dropped {duplicates} exact duplicate candidate windows")
    counts = DiscoveryResult.count_by_basis(deduplicated)
    return DiscoveryResult(
        candidates=deduplicated,
        diagnostics=diagnostics,
        event_count=len(usable),
        core_windows=counts.get("core", 0),
        context_windows=counts.get("context", 0),
        combination_windows=counts.get("combination", 0),
        duplicate_windows_dropped=duplicates,
        cancelled=cancelled,
    )
