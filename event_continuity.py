"""Deterministic contextual event construction from Stage 3 evidence.

The builder groups time-indexed observations into bounded connected regions. It
uses Stage 2 core intervals and verified coverage, removes duplicate overlap
observations, and never turns loudness, motion or cuts into semantic claims.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from context_events import (
    CONTEXT_EVENT_SCHEMA_VERSION,
    EVENT_METHOD,
    ContextEvent,
)
from evidence import EvidenceRecord, EvidenceStatus
from timeline import TimelinePlan, finite_decimal
from timeline_checkpoint import TimelineSession, canonical_hash
from timeline_coverage import ChunkStatus

AUDIO_EVENT_SIGNALS = {
    "peak": "audio_peak",
    "quiet_to_loud": "audio_level_change",
}
VISUAL_EVENT_SIGNALS = {
    "scene_change": "visual_scene_change",
    "activity_burst": "visual_activity",
}
PRIMARY_SIGNALS = frozenset({"audio_peak", "audio_level_change", "visual_scene_change"})
SUPPORT_SIGNALS = frozenset({"audio_activity", "visual_activity"})
FAILED_STATUSES = frozenset({"failed", "retryable"})
UNCERTAIN_CHUNK_STATUSES = frozenset({"attempted", "unverified", "canceled"})
TIME_TOLERANCE = 1e-6


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def _round_time(value: float) -> float:
    return round(value, 6)


def _quantize_time(value: float, tolerance: float) -> float:
    if tolerance <= 0:
        return _round_time(value)
    return _round_time(round(value / tolerance) * tolerance)


def _merge_ranges(ranges: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    items = sorted((_finite_float(start, "range.start"), _finite_float(end, "range.end")) for start, end in ranges)
    merged: list[tuple[float, float]] = []
    for start, end in items:
        if end <= start:
            continue
        if not merged or start > merged[-1][1] + TIME_TOLERANCE:
            merged.append((start, end))
        elif end > merged[-1][1]:
            merged[-1] = (merged[-1][0], end)
    return merged


def _subtract_ranges(base: Iterable[tuple[float, float]], cuts: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    base_merged = _merge_ranges(base)
    cut_merged = _merge_ranges(cuts)
    result: list[tuple[float, float]] = []
    for base_start, base_end in base_merged:
        cursor = base_start
        for cut_start, cut_end in cut_merged:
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
    return _merge_ranges(result)


def _intersect_ranges(left: Iterable[tuple[float, float]], right: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    output: list[tuple[float, float]] = []
    for left_start, left_end in left:
        for right_start, right_end in right:
            start = max(left_start, right_start)
            end = min(left_end, right_end)
            if end > start:
                output.append((start, end))
    return _merge_ranges(output)


@dataclass
class ContinuityConfig:
    """Justified, bounded parameters for temporal continuity."""

    gap_tolerance: float = 0.75
    cross_chunk_gap: float = 1.0
    max_event_seconds: float = 30.0
    context_seconds: float = 1.0
    active_visual_threshold: float = 2.0
    duplicate_tolerance: float = 0.001

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> ContinuityConfig:
        """Build and validate configuration from an optional mapping."""
        values = dict(data or {})
        try:
            config = cls(
                gap_tolerance=float(values.get("gap_tolerance", cls.gap_tolerance)),
                cross_chunk_gap=float(values.get("cross_chunk_gap", cls.cross_chunk_gap)),
                max_event_seconds=float(values.get("max_event_seconds", cls.max_event_seconds)),
                context_seconds=float(values.get("context_seconds", cls.context_seconds)),
                active_visual_threshold=float(values.get("active_visual_threshold", cls.active_visual_threshold)),
                duplicate_tolerance=float(values.get("duplicate_tolerance", cls.duplicate_tolerance)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid continuity configuration: {exc}") from exc
        return config.validated()

    def validated(self) -> ContinuityConfig:
        """Raise ValueError when a parameter is unsafe."""
        gap = _finite_float(self.gap_tolerance, "gap_tolerance")
        cross = _finite_float(self.cross_chunk_gap, "cross_chunk_gap")
        maximum = _finite_float(self.max_event_seconds, "max_event_seconds")
        context = _finite_float(self.context_seconds, "context_seconds")
        active = _finite_float(self.active_visual_threshold, "active_visual_threshold")
        duplicate = _finite_float(self.duplicate_tolerance, "duplicate_tolerance")
        if gap < 0 or cross < 0 or context < 0 or duplicate < 0 or maximum <= 0 or active <= 0:
            raise ValueError("continuity parameters have invalid bounds")
        self.gap_tolerance = gap
        self.cross_chunk_gap = max(cross, gap)
        self.max_event_seconds = maximum
        self.context_seconds = context
        self.active_visual_threshold = active
        self.duplicate_tolerance = duplicate
        return self

    def to_dict(self) -> dict[str, float]:
        """Return a plain parameter document."""
        return {
            "gap_tolerance": self.gap_tolerance,
            "cross_chunk_gap": self.cross_chunk_gap,
            "max_event_seconds": self.max_event_seconds,
            "context_seconds": self.context_seconds,
            "active_visual_threshold": self.active_visual_threshold,
            "duplicate_tolerance": self.duplicate_tolerance,
        }


@dataclass(frozen=True)
class Observation:
    """One deduplicated, time-indexed evidence observation."""

    observation_id: str
    signal: str
    start: float
    end: float
    chunk_id: str
    chunk_index: int
    evidence_type: str
    record_id: str
    record_status: str
    strength: float | None
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable observation document."""
        return {
            "observation_id": self.observation_id,
            "signal": self.signal,
            "start": self.start,
            "end": self.end,
            "chunk_id": self.chunk_id,
            "chunk_index": self.chunk_index,
            "evidence_type": self.evidence_type,
            "record_id": self.record_id,
            "record_status": self.record_status,
            "strength": self.strength,
            "details": dict(self.details),
        }


@dataclass
class CoverageContext:
    """Coverage facts used to constrain continuity claims."""

    source: str
    source_identity: dict[str, Any] = field(default_factory=dict)
    verified: list[tuple[float, float]] = field(default_factory=list)
    gaps: list[tuple[float, float]] = field(default_factory=list)
    chunk_statuses: dict[str, str] = field(default_factory=dict)
    failed_chunks: set[str] = field(default_factory=set)
    missing_chunks: set[str] = field(default_factory=set)
    chunk_intervals: dict[str, tuple[float, float]] = field(default_factory=dict)

    def has_gap_between(self, start: float, end: float) -> bool:
        """Return True when a verified-coverage gap lies inside an open interval."""
        if end <= start:
            return False
        return bool(_intersect_ranges([(start, end)], self.gaps))

    def status_for(self, chunk_id: str) -> str:
        """Return the known coverage status for one chunk."""
        return self.chunk_statuses.get(chunk_id, "unknown")


@dataclass
class Cluster:
    """A connected evidence fragment before final event conversion."""

    observations: list[Observation]
    fragments: list[int]
    diagnostics: list[str] = field(default_factory=list)


@dataclass
class EventBuildResult:
    """Deterministic build outcome with honest diagnostics."""

    events: list[ContextEvent] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    observation_count: int = 0
    duplicate_observations_dropped: int = 0
    coverage_gap_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a serializable build result."""
        return {
            "events": [event.to_dict() for event in self.events],
            "diagnostics": list(self.diagnostics),
            "observation_count": self.observation_count,
            "duplicate_observations_dropped": self.duplicate_observations_dropped,
            "coverage_gap_count": self.coverage_gap_count,
        }


def _coerce_record(value: Any) -> EvidenceRecord:
    if isinstance(value, EvidenceRecord):
        return value.validate()
    if isinstance(value, Mapping):
        return EvidenceRecord.from_dict(value)
    raise ValueError("evidence must be an EvidenceRecord or a record object")


def _bounded_time(value: Any, low: float, high: float, name: str) -> float:
    number = _finite_float(value, name)
    if number < low - TIME_TOLERANCE or number > high + TIME_TOLERANCE:
        raise ValueError(f"{name} lies outside the evidence core interval")
    return _round_time(min(max(number, low), high))


def _strength(event: Mapping[str, Any]) -> float | None:
    for key in ("to_rms", "rms", "amplitude_peak", "mean_abs_diff"):
        if key in event:
            try:
                return _finite_float(event[key], f"event.{key}")
            except (TypeError, ValueError):
                return None
    return None


def _make_observation(
    record: EvidenceRecord,
    source_hash: str,
    signal: str,
    start: float,
    end: float,
    details: Mapping[str, Any],
    tolerance: float,
) -> Observation:
    payload = {
        "schema": CONTEXT_EVENT_SCHEMA_VERSION,
        "source_hash": source_hash,
        "signal": signal,
        "start": _quantize_time(start, tolerance),
        "end": _quantize_time(end, tolerance),
    }
    return Observation(
        observation_id=canonical_hash(payload),
        signal=signal,
        start=_round_time(start),
        end=_round_time(end),
        chunk_id=record.chunk_id,
        chunk_index=record.chunk_index,
        evidence_type=record.evidence_type,
        record_id=record.record_id,
        record_status=record.status,
        strength=_strength(details),
        details=dict(details),
    )


def _record_observations(
    record: EvidenceRecord,
    source_hash: str,
    config: ContinuityConfig,
    diagnostics: list[str],
) -> list[Observation]:
    observations: list[Observation] = []
    low, high = record.core_start, record.core_end
    for event in record.events:
        if not isinstance(event, Mapping):
            diagnostics.append(f"{record.record_id}: ignored non-object evidence event")
            continue
        table = AUDIO_EVENT_SIGNALS if record.evidence_type == "audio" else VISUAL_EVENT_SIGNALS
        signal = table.get(str(event.get("type", "")))
        if signal is None:
            continue
        try:
            start = _bounded_time(event.get("start"), low, high, "event.start")
            end = _bounded_time(event.get("end"), low, high, "event.end")
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"{record.record_id}: ignored invalid evidence event: {exc}"[:1000])
            continue
        if end <= start:
            diagnostics.append(f"{record.record_id}: ignored non-positive evidence event")
            continue
        details = {key: value for key, value in event.items() if key not in {"type", "start", "end"}}
        observations.append(_make_observation(record, source_hash, signal, start, end, details, config.duplicate_tolerance))
    observations.extend(_measurement_observations(record, source_hash, config))
    return observations


def _measurement_observations(
    record: EvidenceRecord,
    source_hash: str,
    config: ContinuityConfig,
) -> list[Observation]:
    observations: list[Observation] = []
    measurements = record.measurements
    if record.evidence_type == "audio":
        raw = measurements.get("windows", [])
        if not isinstance(raw, list):
            return observations
        threshold = _safe_float(record.parameters.get("quiet_threshold", 0.015), 0.015)
        for window in raw:
            if not isinstance(window, Mapping):
                continue
            rms = _safe_float(window.get("rms"), 0.0)
            if rms <= threshold:
                continue
            try:
                start = _bounded_time(window.get("start"), record.core_start, record.core_end, "window.start")
                end = _bounded_time(window.get("end"), record.core_start, record.core_end, "window.end")
            except (TypeError, ValueError):
                continue
            if end > start:
                observations.append(
                    _make_observation(
                        record,
                        source_hash,
                        "audio_activity",
                        start,
                        end,
                        {"rms": rms, "basis": "measurement_window"},
                        config.duplicate_tolerance,
                    )
                )
        return observations
    raw = measurements.get("sampled_frames", [])
    if not isinstance(raw, list):
        return observations
    for sample in raw:
        if not isinstance(sample, Mapping):
            continue
        diff = _safe_float(sample.get("mean_abs_diff"), 0.0)
        if diff < config.active_visual_threshold:
            continue
        try:
            start = _bounded_time(sample.get("start"), record.core_start, record.core_end, "sample.start")
            end = _bounded_time(sample.get("end"), record.core_start, record.core_end, "sample.end")
        except (TypeError, ValueError):
            continue
        if end > start:
            observations.append(
                _make_observation(
                    record,
                    source_hash,
                    "visual_activity",
                    start,
                    end,
                    {"mean_abs_diff": diff, "basis": "sampled_frame"},
                    config.duplicate_tolerance,
                )
            )
    return observations


def _safe_float(value: Any, default: float) -> float:
    try:
        return _finite_float(value, "measurement")
    except (TypeError, ValueError):
        return default


def _build_coverage(
    session: TimelineSession | None,
    records: Sequence[EvidenceRecord],
    plan: TimelinePlan | None,
    source_identity: dict[str, Any] | None,
) -> CoverageContext:
    if session is not None:
        verified: list[tuple[float, float]] = []
        statuses: dict[str, str] = {}
        failed: set[str] = set()
        missing: set[str] = set()
        intervals: dict[str, tuple[float, float]] = {}
        for chunk_id, state in session.coverage.chunks.items():
            status = state.status.value if isinstance(state.status, ChunkStatus) else str(state.status)
            statuses[chunk_id] = status
            intervals[chunk_id] = (state.core_start, state.core_end)
            if state.status == ChunkStatus.COMPLETED and state.success_interval is not None:
                verified.append((state.success_interval.start, state.success_interval.end))
            elif status in FAILED_STATUSES:
                failed.add(chunk_id)
            elif status in UNCERTAIN_CHUNK_STATUSES or status == "planned":
                missing.add(chunk_id)
        gaps = [(item.start, item.end) for item in session.coverage.uncovered_intervals()]
        return CoverageContext(
            source="session",
            source_identity=dict(session.source_identity),
            verified=verified,
            gaps=gaps,
            chunk_statuses=statuses,
            failed_chunks=failed,
            missing_chunks=missing,
            chunk_intervals=intervals,
        )

    identity = dict(source_identity or next((dict(item.source_identity) for item in records), {}))
    verified = [
        (item.core_start, item.core_end)
        for item in records
        if item.status != EvidenceStatus.FAILED.value
    ]
    statuses = {
        item.chunk_id: "failed" if item.status == EvidenceStatus.FAILED.value else "completed"
        for item in records
    }
    intervals = {item.chunk_id: (item.core_start, item.core_end) for item in records}
    failed = {item.chunk_id for item in records if item.status == EvidenceStatus.FAILED.value}
    missing: set[str] = set()
    gaps: list[tuple[float, float]] = []
    if plan is not None:
        gaps = _subtract_ranges([(0.0, plan.duration)], verified)
        for chunk in plan.chunks:
            intervals.setdefault(chunk.chunk_id, (chunk.core_start, chunk.core_end))
        missing = {chunk.chunk_id for chunk in plan.chunks} - set(statuses)
    return CoverageContext(
        source="records",
        source_identity=identity,
        verified=verified,
        gaps=gaps,
        chunk_statuses=statuses,
        failed_chunks=failed,
        missing_chunks=missing,
        chunk_intervals=intervals,
    )


def _can_merge(
    left: Observation,
    right: Observation,
    config: ContinuityConfig,
    coverage: CoverageContext,
) -> tuple[bool, str]:
    gap = right.start - left.end
    chunk_delta = abs(right.chunk_index - left.chunk_index)
    if chunk_delta > 1:
        return False, "non_adjacent_chunks"
    if chunk_delta == 1:
        if gap > config.cross_chunk_gap:
            return False, "cross_chunk_gap"
    elif gap > config.gap_tolerance:
        return False, "temporal_gap"
    if coverage.has_gap_between(left.end, right.start):
        return False, "coverage_gap"
    for chunk_id in (left.chunk_id, right.chunk_id):
        status = coverage.status_for(chunk_id)
        if status in FAILED_STATUSES or status in UNCERTAIN_CHUNK_STATUSES:
            return False, "uncertain_chunk"
    return True, ""


def _cluster_observations(
    observations: Sequence[Observation],
    config: ContinuityConfig,
    coverage: CoverageContext,
) -> tuple[list[Cluster], list[str]]:
    diagnostics: list[str] = []
    initial: list[Cluster] = []
    current: list[Observation] = []
    for observation in observations:
        if current:
            allowed, _ = _can_merge(current[-1], observation, config, coverage)
            if not allowed:
                initial.append(Cluster(current, [len(initial)]))
                current = []
        current.append(observation)
    if current:
        initial.append(Cluster(current, [len(initial)]))

    reconciled: list[Cluster] = []
    for cluster in initial:
        if reconciled:
            allowed, _ = _can_merge(reconciled[-1].observations[-1], cluster.observations[0], config, coverage)
            if allowed:
                reconciled[-1].observations.extend(cluster.observations)
                reconciled[-1].fragments.extend(cluster.fragments)
                diagnostics.append(f"merged evidence fragment {cluster.fragments[0]} into earlier fragment")
                continue
        reconciled.append(cluster)
    return reconciled, diagnostics


def _split_long_clusters(clusters: Sequence[Cluster], config: ContinuityConfig) -> list[Cluster]:
    output: list[Cluster] = []
    pending = list(clusters)
    while pending:
        cluster = pending.pop()
        observations = cluster.observations
        cursor = 0
        while cursor < len(observations):
            window_start = observations[cursor].start
            last_index = cursor
            cut_index: int | None = None
            largest_gap = -1.0
            window_messages: list[str] = []
            for index in range(cursor + 1, len(observations)):
                if observations[index].end - window_start > config.max_event_seconds + TIME_TOLERANCE:
                    break
                gap = observations[index].start - observations[index - 1].end
                if gap >= largest_gap and gap > 0:
                    largest_gap = gap
                    cut_index = index
                last_index = index
            if last_index == len(observations) - 1:
                output.append(
                    Cluster(
                        observations[cursor:],
                        list(cluster.fragments),
                        [*cluster.diagnostics, *window_messages],
                    )
                )
                break
            if cut_index is None or cut_index <= cursor:
                cut_index = cursor + 1
                reason = f"event span exceeded limit of {config.max_event_seconds:.3f}s; split at observation boundary"
            else:
                reason = f"event span exceeded limit of {config.max_event_seconds:.3f}s; split at {largest_gap:.3f}s gap"
            window_messages.append(reason)
            output.append(
                Cluster(
                    observations[cursor:cut_index],
                    list(cluster.fragments),
                    [*cluster.diagnostics, *window_messages],
                )
            )
            cursor = cut_index
    output.sort(key=lambda item: (item.observations[0].start, item.observations[0].end))
    return output


def _evidence_refs(observations: Sequence[Observation]) -> list[dict[str, Any]]:
    refs: dict[str, dict[str, Any]] = {}
    for observation in observations:
        refs.setdefault(
            observation.record_id,
            {
                "record_id": observation.record_id,
                "evidence_type": observation.evidence_type,
                "chunk_id": observation.chunk_id,
                "status": observation.record_status,
            },
        )
    return [refs[key] for key in sorted(refs)]


def _continuity_info(
    cluster: Cluster,
    start: float,
    end: float,
    config: ContinuityConfig,
    coverage: CoverageContext,
) -> dict[str, Any]:
    chunk_pairs = sorted({(item.chunk_index, item.chunk_id) for item in cluster.observations})
    chunk_ids = [chunk_id for _, chunk_id in chunk_pairs]
    indices = {chunk_id: index for index, chunk_id in chunk_pairs}
    pair_keys = {
        (left.chunk_id, right.chunk_id)
        for left, right in zip(cluster.observations, cluster.observations[1:], strict=False)
    }
    links = []
    for left, right in sorted(pair_keys):
        if left == right:
            kind = "same_chunk"
        elif abs(indices[left] - indices[right]) == 1:
            kind = "adjacent_chunk"
        else:
            kind = "non_adjacent_chunk"
        links.append({"from_chunk": left, "to_chunk": right, "kind": kind})
    window = (start - config.context_seconds, end + config.context_seconds)
    blocked = [
        {"start": _round_time(gap_start), "end": _round_time(gap_end)}
        for gap_start, gap_end in _intersect_ranges([window], coverage.gaps)
    ]
    return {
        "method": EVENT_METHOD,
        "gap_tolerance": config.gap_tolerance,
        "cross_chunk_gap": config.cross_chunk_gap,
        "max_event_seconds": config.max_event_seconds,
        "cross_chunk": len(chunk_ids) > 1,
        "chunk_order": chunk_ids,
        "links": links,
        "merged_fragments": len(cluster.fragments),
        "fragment_ids": list(cluster.fragments),
        "blocked_by_gaps": blocked,
        "coverage_source": coverage.source,
    }


def _region(
    start: float,
    end: float,
    observations: Sequence[Observation],
    status: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "start": _round_time(start),
        "end": _round_time(end),
        "status": status,
        "reason": reason,
        "signals": sorted({item.signal for item in observations}),
        "evidence_refs": sorted({item.record_id for item in observations}),
    }


def _structure_info(
    observations: Sequence[Observation],
    start: float,
    end: float,
    config: ContinuityConfig,
    coverage: CoverageContext,
) -> dict[str, Any]:
    primary = [item for item in observations if item.signal in PRIMARY_SIGNALS]
    support = [item for item in observations if item.signal in SUPPORT_SIGNALS]
    if primary:
        core_start = min(item.start for item in primary)
        core_end = max(item.end for item in primary)
        core_status = "supported"
        core_reason = "derived from level-change, peak or scene-change observations"
    else:
        core_start, core_end = start, end
        core_status = "uncertain"
        core_reason = "only low-level activity observations; no clear onset indicator"
    before = [item for item in support if item.start < core_start and item.end <= core_start + TIME_TOLERANCE]
    after = [item for item in support if item.end > core_end and item.start >= core_end - TIME_TOLERANCE]
    buildup_status = "supported" if before else "unavailable"
    aftermath_status = "supported" if after else "unavailable"
    if core_start - start > config.context_seconds:
        buildup_status = "uncertain"
    if end - core_end > config.context_seconds:
        aftermath_status = "uncertain"
    if coverage.has_gap_between(start, core_start):
        buildup_status = "uncertain"
    if coverage.has_gap_between(core_end, end):
        aftermath_status = "uncertain"
    return {
        "buildup": _region(
            start,
            core_start,
            before,
            buildup_status,
            "earlier activity observations within the connected region",
        ),
        "core": _region(core_start, core_end, primary or support, core_status, core_reason),
        "aftermath": _region(
            core_end,
            end,
            after,
            aftermath_status,
            "later activity observations within the connected region",
        ),
        "classification": "temporal_position_only",
    }


def _coverage_info(
    chunk_ids: Sequence[str],
    start: float,
    end: float,
    config: ContinuityConfig,
    coverage: CoverageContext,
) -> dict[str, Any]:
    window = (start - config.context_seconds, end + config.context_seconds)
    gaps = [
        {"start": _round_time(gap_start), "end": _round_time(gap_end)}
        for gap_start, gap_end in _intersect_ranges([window], coverage.gaps)
    ]
    verified = [
        {"start": _round_time(max(item_start, window[0])), "end": _round_time(min(item_end, window[1]))}
        for item_start, item_end in coverage.verified
        if min(item_end, window[1]) > max(item_start, window[0])
    ]
    nearby = [
        chunk_id
        for chunk_id, interval in coverage.chunk_intervals.items()
        if _intersect_ranges([window], [interval])
    ]
    related_chunks = sorted(set(chunk_ids) | set(nearby))
    statuses = {chunk_id: coverage.status_for(chunk_id) for chunk_id in related_chunks}
    failed = sorted(
        chunk_id
        for chunk_id in related_chunks
        if chunk_id in coverage.failed_chunks or statuses[chunk_id] in FAILED_STATUSES
    )
    missing = sorted(
        chunk_id
        for chunk_id in related_chunks
        if chunk_id in coverage.missing_chunks or statuses[chunk_id] in UNCERTAIN_CHUNK_STATUSES
    )
    if coverage.source == "session":
        status = "incomplete" if gaps or failed or missing else "verified"
    elif coverage.source == "records" and gaps:
        status = "incomplete"
    elif coverage.source == "records":
        status = "verified"
    else:
        status = "unknown"
    return {
        "status": status,
        "source": coverage.source,
        "gaps": gaps,
        "verified_intervals": verified,
        "chunk_statuses": statuses,
        "failed_chunks": failed,
        "missing_chunks": missing,
    }


def _certainty_info(
    observations: Sequence[Observation],
    coverage_info: Mapping[str, Any],
) -> dict[str, Any]:
    signals = sorted({item.evidence_type for item in observations})
    degraded = sorted({item.record_id for item in observations if item.record_status == "degraded"})
    reasons: list[str] = []
    if coverage_info["status"] == "incomplete":
        reasons.append("coverage gap or failed chunk intersects the event context")
    if degraded:
        reasons.append("one or more evidence records are degraded")
    if coverage_info["status"] == "incomplete" or degraded:
        level = "incomplete"
    elif len(signals) > 1:
        level = "multi_signal"
    else:
        level = "single_signal"
    return {
        "level": level,
        "signals": signals,
        "degraded_records": degraded,
        "reasons": reasons,
        "meaning": "evidence modality and coverage only; not semantic confidence",
    }


def _event_status(coverage_info: Mapping[str, Any], certainty: Mapping[str, Any]) -> str:
    if coverage_info["status"] == "incomplete":
        return "incomplete"
    if coverage_info["status"] == "unknown" or certainty["level"] == "incomplete":
        return "uncertain"
    return "constructed"


def _build_event(
    cluster: Cluster,
    config: ContinuityConfig,
    coverage: CoverageContext,
    source_identity: dict[str, Any],
) -> ContextEvent:
    observations = sorted(
        cluster.observations,
        key=lambda item: (item.start, item.end, item.signal, item.observation_id),
    )
    start = _round_time(min(item.start for item in observations))
    end = _round_time(max(item.end for item in observations))
    chunk_pairs = sorted({(item.chunk_index, item.chunk_id) for item in observations})
    chunk_ids = [chunk_id for _, chunk_id in chunk_pairs]
    continuity = _continuity_info(cluster, start, end, config, coverage)
    structure = _structure_info(observations, start, end, config, coverage)
    coverage_info = _coverage_info(chunk_ids, start, end, config, coverage)
    certainty = _certainty_info(observations, coverage_info)
    event = ContextEvent(
        source_identity=dict(source_identity),
        status=_event_status(coverage_info, certainty),
        start=start,
        end=end,
        chunk_ids=chunk_ids,
        evidence_refs=_evidence_refs(observations),
        observations=[item.to_dict() for item in observations],
        continuity=continuity,
        structure=structure,
        coverage=coverage_info,
        certainty=certainty,
        diagnostics=list(cluster.diagnostics),
        parameters=config.to_dict(),
    )
    return event.validate()


def build_events(
    records: Iterable[Any],
    *,
    session: TimelineSession | None = None,
    plan: TimelinePlan | None = None,
    source_identity: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> EventBuildResult:
    """Construct deterministic bounded events from evidence records."""
    settings = ContinuityConfig.from_mapping(config)
    record_list: list[EvidenceRecord] = []
    diagnostics: list[str] = []
    for raw in records:
        try:
            record_list.append(_coerce_record(raw))
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid evidence: {str(exc)[:500]}")
    identity = dict(source_identity) if source_identity is not None else None
    coverage = _build_coverage(session, record_list, plan, identity)
    identity = dict(identity or coverage.source_identity)
    if not identity:
        diagnostics.append("no source identity available; no events constructed")
        return EventBuildResult(diagnostics=diagnostics)

    source_hash = canonical_hash(identity)
    raw_observations: list[Observation] = []
    for record in record_list:
        if canonical_hash(record.source_identity) != source_hash:
            diagnostics.append(f"{record.record_id}: skipped evidence from a different source")
            continue
        if record.status == EvidenceStatus.FAILED.value:
            diagnostics.append(f"{record.record_id}: failed evidence contributes no observations")
            continue
        if record.status in {EvidenceStatus.NO_AUDIO.value, EvidenceStatus.NO_VIDEO.value}:
            diagnostics.append(f"{record.record_id}: {record.status} evidence has no observations")
        if record.status == EvidenceStatus.DEGRADED.value:
            diagnostics.append(f"{record.record_id}: degraded evidence may be partial")
        raw_observations.extend(_record_observations(record, source_hash, settings, diagnostics))

    raw_observations.sort(
        key=lambda item: (item.observation_id, item.record_id, item.chunk_id, item.signal, item.start, item.end)
    )
    deduplicated: list[Observation] = []
    seen: set[str] = set()
    duplicates = 0
    for observation in raw_observations:
        if observation.observation_id in seen:
            duplicates += 1
            continue
        seen.add(observation.observation_id)
        deduplicated.append(observation)
    if duplicates:
        diagnostics.append(f"removed {duplicates} duplicate overlap observations")

    deduplicated.sort(key=lambda item: (item.start, item.end, item.signal, item.observation_id))
    clusters, cluster_diagnostics = _cluster_observations(deduplicated, settings, coverage)
    diagnostics.extend(cluster_diagnostics)
    clusters = _split_long_clusters(clusters, settings)
    for cluster in clusters:
        diagnostics.extend(cluster.diagnostics)
    events = [_build_event(cluster, settings, coverage, identity) for cluster in clusters]
    events.sort(key=lambda item: (item.start, item.end, item.event_id))
    return EventBuildResult(
        events=events,
        diagnostics=diagnostics,
        observation_count=len(deduplicated),
        duplicate_observations_dropped=duplicates,
        coverage_gap_count=len(coverage.gaps),
    )


def build_events_from_session(
    session: TimelineSession,
    records_by_chunk: Mapping[str, Sequence[Any]] | None = None,
    config: Mapping[str, Any] | None = None,
) -> EventBuildResult:
    """Build events from per-chunk evidence using an existing Stage 2 session."""
    if records_by_chunk is None:
        records_by_chunk = {}
    if not isinstance(records_by_chunk, Mapping):
        raise TypeError("records_by_chunk must be an object keyed by chunk_id")
    records: list[Any] = []
    for chunk_id, items in records_by_chunk.items():
        if chunk_id not in session.coverage.chunks:
            raise KeyError(f"unknown chunk_id: {chunk_id}")
        if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
            raise TypeError(f"evidence for {chunk_id} must be a sequence")
        records.extend(items)
    return build_events(records, session=session, config=config)
