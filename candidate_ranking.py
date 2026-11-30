"""Evidence-grounded global ranking for Stage 5 candidates.

All scores are bounded, inspectable heuristics derived from measured Stage 2-4
evidence. They are not probabilities, not semantic judgements and not claims
about viral performance. Ranking is global: every candidate is compared against
the entire analyzed timeline, never only against its own chunk.
"""
from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from candidate_discovery import DiscoveryResult, discover_candidates
from candidate_models import (
    RANKING_METHOD,
    CandidateStatus,
    ClipCandidate,
    coerce_candidate,
    window_iou,
)
from timeline import finite_decimal
from timeline_checkpoint import canonical_hash

DEFAULT_WEIGHTS: dict[str, float] = {
    "activity_intensity": 0.15,
    "audio_activity": 0.12,
    "visual_change": 0.12,
    "contextual_continuity": 0.10,
    "event_completeness": 0.10,
    "signal_consistency": 0.12,
    "evidence_coverage": 0.17,
    "context_value": 0.12,
    "duration_fit": 0.0,
}
OPTIONAL_COMPONENTS = frozenset({"duration_fit"})
AUDIO_SIGNALS = frozenset({"audio_peak", "audio_level_change", "audio_activity"})
VISUAL_SIGNALS = frozenset({"visual_scene_change", "visual_activity"})


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _round_score(value: float) -> float:
    return round(value, 6)


@dataclass
class RankingConfig:
    """Documented heuristic weights and redundancy controls."""

    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    strength_reference: dict[str, float] = field(default_factory=lambda: {"audio": 0.5, "visual": 30.0})
    observation_saturation: float = 8.0
    duplicate_iou: float = 0.96
    dedup_time_tolerance: float = 0.25
    overlap_iou: float = 0.20
    overlap_penalty: float = 0.25
    shared_event_penalty: float = 0.18
    region_seconds: float = 30.0
    region_tolerance: int = 2
    crowding_penalty: float = 0.06
    preferred_min_seconds: float | None = None
    preferred_max_seconds: float | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> RankingConfig:
        """Build and validate configuration from an optional mapping."""
        values = dict(data or {})
        raw_weights = values.get("weights", DEFAULT_WEIGHTS)
        if not isinstance(raw_weights, Mapping):
            raise TypeError("ranking weights must be an object")
        weights = dict(DEFAULT_WEIGHTS)
        for name, value in raw_weights.items():
            key = str(name)
            if key not in DEFAULT_WEIGHTS and key not in OPTIONAL_COMPONENTS:
                raise ValueError(f"unknown ranking component: {key}")
            weights[key] = _finite_float(value, f"weights.{key}")
        raw_references = values.get("strength_reference", {"audio": 0.5, "visual": 30.0})
        if not isinstance(raw_references, Mapping):
            raise TypeError("strength_reference must be an object")
        references = {str(key): _finite_float(value, "strength_reference") for key, value in raw_references.items()}
        try:
            config = cls(
                weights=weights,
                strength_reference=references,
                observation_saturation=float(values.get("observation_saturation", cls.observation_saturation)),
                duplicate_iou=float(values.get("duplicate_iou", cls.duplicate_iou)),
                dedup_time_tolerance=float(values.get("dedup_time_tolerance", cls.dedup_time_tolerance)),
                overlap_iou=float(values.get("overlap_iou", cls.overlap_iou)),
                overlap_penalty=float(values.get("overlap_penalty", cls.overlap_penalty)),
                shared_event_penalty=float(values.get("shared_event_penalty", cls.shared_event_penalty)),
                region_seconds=float(values.get("region_seconds", cls.region_seconds)),
                region_tolerance=int(values.get("region_tolerance", cls.region_tolerance)),
                crowding_penalty=float(values.get("crowding_penalty", cls.crowding_penalty)),
                preferred_min_seconds=values.get("preferred_min_seconds"),
                preferred_max_seconds=values.get("preferred_max_seconds"),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid ranking configuration: {exc}") from exc
        return config.validated()

    def validated(self) -> RankingConfig:
        """Raise ValueError when a parameter is unsafe."""
        for name, weight in self.weights.items():
            if _finite_float(weight, name) < 0:
                raise ValueError("ranking weights cannot be negative")
            self.weights[name] = weight
        for numeric in (
            self.observation_saturation,
            self.duplicate_iou,
            self.dedup_time_tolerance,
            self.overlap_iou,
            self.overlap_penalty,
            self.shared_event_penalty,
            self.region_seconds,
            self.crowding_penalty,
        ):
            if _finite_float(numeric, "ranking parameter") < 0:
                raise ValueError("ranking parameters cannot be negative")
        if not 0 <= self.duplicate_iou <= 1 or not 0 <= self.overlap_iou <= 1:
            raise ValueError("overlap thresholds must lie in [0, 1]")
        if self.observation_saturation <= 0 or self.region_seconds <= 0:
            raise ValueError("saturation and region size must be positive")
        if isinstance(self.region_tolerance, bool) or not isinstance(self.region_tolerance, int) or self.region_tolerance < 1:
            raise ValueError("region_tolerance must be a positive integer")
        if not any(weight > 0 for weight in self.weights.values()):
            raise ValueError("at least one ranking weight must be positive")
        if self.preferred_min_seconds is not None:
            self.preferred_min_seconds = _finite_float(self.preferred_min_seconds, "preferred_min_seconds")
        if self.preferred_max_seconds is not None:
            self.preferred_max_seconds = _finite_float(self.preferred_max_seconds, "preferred_max_seconds")
        if (
            self.preferred_min_seconds is not None
            and self.preferred_max_seconds is not None
            and self.preferred_max_seconds < self.preferred_min_seconds
        ):
            raise ValueError("preferred duration range is inverted")
        duration_configured = self.preferred_min_seconds is not None or self.preferred_max_seconds is not None
        if duration_configured:
            if self.weights.get("duration_fit", 0.0) <= 0:
                self.weights["duration_fit"] = 0.10
        else:
            self.weights["duration_fit"] = 0.0
        return self

    def to_dict(self) -> dict[str, Any]:
        """Return a plain parameter document."""
        return {
            "weights": dict(self.weights),
            "strength_reference": dict(self.strength_reference),
            "observation_saturation": self.observation_saturation,
            "duplicate_iou": self.duplicate_iou,
            "dedup_time_tolerance": self.dedup_time_tolerance,
            "overlap_iou": self.overlap_iou,
            "overlap_penalty": self.overlap_penalty,
            "shared_event_penalty": self.shared_event_penalty,
            "region_seconds": self.region_seconds,
            "region_tolerance": self.region_tolerance,
            "crowding_penalty": self.crowding_penalty,
            "preferred_min_seconds": self.preferred_min_seconds,
            "preferred_max_seconds": self.preferred_max_seconds,
        }


@dataclass
class CandidateRankingResult:
    """Global ranking outcome retaining every candidate and every discard."""

    candidates: list[ClipCandidate] = field(default_factory=list)
    discarded: list[dict[str, Any]] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)
    evaluated_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return a fully serializable ranking document."""
        return {
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "discarded": [dict(item) for item in self.discarded],
            "diagnostics": list(self.diagnostics),
            "parameters": dict(self.parameters),
            "evaluated_count": self.evaluated_count,
        }


def _component(
    value: float,
    basis: str,
    evidence: Sequence[str],
    reason: str,
) -> dict[str, Any]:
    return {
        "value": _round_score(_clamp(value)),
        "basis": basis,
        "evidence": list(evidence),
        "reason": reason,
    }


def _summaries(candidate: ClipCandidate) -> list[Mapping[str, Any]]:
    support = candidate.support.get("events", [])
    if not isinstance(support, list):
        return []
    return [item for item in support if isinstance(item, Mapping)]


def _normalised_strength(signal: str, strength: float, config: RankingConfig) -> float:
    kind = "audio" if signal in AUDIO_SIGNALS else "visual"
    reference = _finite_float(config.strength_reference.get(kind, 1.0), "strength_reference")
    return _clamp(strength / reference) if reference > 0 else 0.0


def _quality_components(candidate: ClipCandidate, config: RankingConfig) -> tuple[dict[str, Any], list[str]]:
    components: dict[str, Any] = {}
    omitted: list[str] = []
    summaries = _summaries(candidate)
    signals = sorted({str(item) for summary in summaries for item in summary.get("signals", [])})
    strengths: dict[str, float] = {}
    for summary in summaries:
        raw = summary.get("max_strengths", {})
        if not isinstance(raw, Mapping):
            continue
        for signal, strength in raw.items():
            if signal not in signals:
                continue
            try:
                number = _finite_float(strength, "strength")
            except (TypeError, ValueError):
                continue
            strengths[str(signal)] = max(strengths.get(str(signal), 0.0), number)
    activity_values = [_normalised_strength(signal, strength, config) for signal, strength in strengths.items()]
    density = _clamp(len(signals) / config.observation_saturation)
    intensity = (max(activity_values) if activity_values else 0.0) * 0.7 + density * 0.3
    components["activity_intensity"] = _component(
        intensity,
        "measured",
        signals,
        "normalised measured observation strengths plus signal count; reference values are heuristic",
    )

    audio_signals = sorted(set(signals) & AUDIO_SIGNALS)
    if audio_signals:
        peak = max(strengths.get(signal, 0.0) for signal in audio_signals)
        audio_value = _clamp(0.5 * len(audio_signals) / config.observation_saturation + 0.5 * _normalised_strength("audio_peak", peak, config))
        components["audio_activity"] = _component(
            audio_value,
            "measured",
            audio_signals,
            "measured audio observations and peak strength relative to configured reference",
        )
    else:
        omitted.append("audio_activity")

    visual_signals = sorted(set(signals) & VISUAL_SIGNALS)
    if visual_signals:
        peak = max(strengths.get(signal, 0.0) for signal in visual_signals)
        visual_value = _clamp(0.5 * len(visual_signals) / config.observation_saturation + 0.5 * _normalised_strength("visual_scene_change", peak, config))
        components["visual_change"] = _component(
            visual_value,
            "measured",
            visual_signals,
            "measured visual change observations and strength relative to configured reference",
        )
    else:
        omitted.append("visual_change")

    continuity_values: list[float] = []
    continuity_evidence: list[str] = []
    for summary in summaries:
        continuity = summary.get("continuity", {})
        if not isinstance(continuity, Mapping):
            continue
        value = 0.0
        if continuity.get("cross_chunk"):
            value += 0.5
            continuity_evidence.append(f"{summary.get('event_id')}:cross_chunk")
        if _finite_float(continuity.get("links", 0), "links") > 1:
            value += 0.25
            continuity_evidence.append(f"{summary.get('event_id')}:links")
        if _finite_float(continuity.get("merged_fragments", 0), "merged_fragments") > 1:
            value += 0.25
            continuity_evidence.append(f"{summary.get('event_id')}:merged_fragments")
        continuity_values.append(_clamp(value))
    if continuity_values:
        components["contextual_continuity"] = _component(
            max(continuity_values),
            "heuristic",
            continuity_evidence,
            "Stage 4 cross-chunk links and merged fragments; weights interpret continuity, not meaning",
        )
    else:
        omitted.append("contextual_continuity")

    completeness_values: list[float] = []
    completeness_evidence: list[str] = []
    region_weights = {"core": 0.6, "buildup": 0.2, "aftermath": 0.2}
    for summary in summaries:
        structure = summary.get("structure", {})
        if not isinstance(structure, Mapping):
            continue
        value = 0.0
        for name, weight in region_weights.items():
            status = str(structure.get(name, "unavailable"))
            if status == "supported":
                value += weight
            elif status == "uncertain":
                value += weight * 0.5
            if status != "unavailable":
                completeness_evidence.append(f"{summary.get('event_id')}:{name}={status}")
        completeness_values.append(_clamp(value))
    if completeness_values:
        components["event_completeness"] = _component(
            max(completeness_values),
            "heuristic",
            completeness_evidence,
            "Stage 4 region statuses mapped to bounded weights; no missing region is treated as present",
        )
    else:
        omitted.append("event_completeness")

    positive_types = sorted({str(item) for summary in summaries for item in summary.get("evidence_types", [])})
    degraded = sorted(
        {
            str(item)
            for summary in summaries
            for item in summary.get("non_positive_refs", [])
            if isinstance(item, str)
        }
    )
    consistency = _clamp(len(positive_types) / 2.0) * (0.5 if degraded else 1.0)
    if positive_types:
        components["signal_consistency"] = _component(
            consistency,
            "heuristic",
            [*positive_types, *(f"non_positive:{item}" for item in degraded)],
            "distinct positive evidence modalities, reduced when evidence is non-positive",
        )
    else:
        omitted.append("signal_consistency")

    coverage_values: list[float] = []
    coverage_evidence: list[str] = []
    for summary in summaries:
        coverage = summary.get("coverage", {})
        if not isinstance(coverage, Mapping):
            continue
        status = str(coverage.get("status", "unknown"))
        base = {"verified": 1.0, "incomplete": 0.25, "unknown": 0.4}.get(status, 0.2)
        failed = coverage.get("failed_chunks", [])
        missing = coverage.get("missing_chunks", [])
        penalty = 0.15 * (len(failed) + len(missing)) if isinstance(failed, list) and isinstance(missing, list) else 0.0
        coverage_values.append(_clamp(base - penalty))
        coverage_evidence.append(f"{summary.get('event_id')}:{status}")
        if isinstance(failed, list):
            coverage_evidence.extend(str(item) for item in failed)
        if isinstance(missing, list):
            coverage_evidence.extend(str(item) for item in missing)
    if coverage_values:
        components["evidence_coverage"] = _component(
            min(coverage_values),
            "measured",
            coverage_evidence,
            "worst Stage 2 verified-coverage status across contributing events",
        )
    else:
        omitted.append("evidence_coverage")

    context_values: list[float] = []
    context_evidence: list[str] = []
    for summary in summaries:
        structure = summary.get("structure", {})
        if not isinstance(structure, Mapping):
            continue
        value = 0.0
        for name in ("buildup", "aftermath"):
            status = str(structure.get(name, "unavailable"))
            if status == "supported":
                value += 0.5
            elif status == "uncertain":
                value += 0.25
            if status != "unavailable":
                context_evidence.append(f"{summary.get('event_id')}:{name}={status}")
        context_values.append(_clamp(value))
    if context_values:
        components["context_value"] = _component(
            max(context_values),
            "heuristic",
            context_evidence,
            "supported or uncertain buildup/aftermath regions; temporal position only",
        )
    else:
        omitted.append("context_value")

    if config.preferred_min_seconds is not None or config.preferred_max_seconds is not None:
        low = config.preferred_min_seconds if config.preferred_min_seconds is not None else 0.0
        high = config.preferred_max_seconds if config.preferred_max_seconds is not None else float("inf")
        duration = candidate.duration
        fit = 1.0 if low <= duration <= high else 0.25
        components["duration_fit"] = _component(
            fit,
            "heuristic",
            [f"duration={candidate.duration:.3f}", f"preferred=[{low},{high}]"],
            "configured duration suitability only; disabled unless the caller configures a preference",
        )
    return components, omitted


def _base_score(components: Mapping[str, Any], config: RankingConfig) -> float:
    active = [(name, item) for name, item in components.items() if name in config.weights and config.weights[name] > 0]
    total_weight = sum(config.weights[name] for name, _ in active)
    if total_weight <= 0:
        return 0.0
    return _clamp(sum(config.weights[name] * item["value"] for name, item in active) / total_weight)


def _candidate_hash(candidate: ClipCandidate) -> str:
    return canonical_hash(candidate.source_identity)


def deduplicate_candidates(
    candidates: Iterable[Any],
    *,
    config: Mapping[str, Any] | None = None,
    already_isolated: bool = False,
) -> tuple[list[ClipCandidate], list[dict[str, Any]], list[str]]:
    """Conservatively mark near-duplicate windows as discarded, retaining all input."""
    settings = RankingConfig.from_mapping(config)
    records: list[ClipCandidate] = []
    diagnostics: list[str] = []
    for record in candidates:
        try:
            candidate = coerce_candidate(record)
            records.append(candidate if already_isolated else copy.deepcopy(candidate))
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid candidate: {str(exc)[:500]}")
    ordered = sorted(records, key=lambda item: (-_base_score(item.quality.get("components", {}), settings), item.candidate_id))
    bucket_size = max(1.0, settings.dedup_time_tolerance)
    buckets: dict[int, list[ClipCandidate]] = {}
    hashes: dict[str, str] = {}
    kept: list[ClipCandidate] = []
    discarded: list[dict[str, Any]] = []
    for candidate in ordered:
        candidate_bucket = int(candidate.start // bucket_size)
        nearby: list[ClipCandidate] = []
        for key in (candidate_bucket - 1, candidate_bucket, candidate_bucket + 1):
            nearby.extend(buckets.get(key, []))
        candidate_hash = _candidate_hash(candidate)
        duplicate = None
        for other in nearby:
            if candidate_hash != hashes[other.candidate_id]:
                continue
            if set(candidate.event_ids) != set(other.event_ids):
                continue
            if candidate.discovery.get("basis") != other.discovery.get("basis"):
                continue
            if (
                abs(candidate.start - other.start) > settings.dedup_time_tolerance
                or abs(candidate.end - other.end) > settings.dedup_time_tolerance
            ):
                continue
            if window_iou(candidate.start, candidate.end, other.start, other.end) >= settings.duplicate_iou:
                duplicate = other
                break
        if duplicate is None:
            kept.append(candidate)
            hashes[candidate.candidate_id] = candidate_hash
            buckets.setdefault(candidate_bucket, []).append(candidate)
            continue
        candidate.status = CandidateStatus.DISCARDED.value
        entry = {
            "candidate_id": candidate.candidate_id,
            "duplicate_of": duplicate.candidate_id,
            "reason": "near-identical window with the same events and discovery basis",
            "start": candidate.start,
            "end": candidate.end,
        }
        discarded.append(entry)
        diagnostics.append(f"discarded {candidate.candidate_id} as a duplicate of {duplicate.candidate_id}")
    return kept, discarded, diagnostics


def build_ranking(
    candidates: Iterable[Any],
    *,
    config: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> CandidateRankingResult:
    """Compute quality components, deduplicate and rank all candidates globally."""
    settings = RankingConfig.from_mapping(config)
    records: list[ClipCandidate] = []
    diagnostics: list[str] = []
    for record in candidates:
        if cancel is not None and cancel():
            diagnostics.append("cancelled while reading candidates")
            return CandidateRankingResult(diagnostics=diagnostics, parameters=settings.to_dict())
        try:
            candidate = copy.deepcopy(coerce_candidate(record))
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid candidate: {str(exc)[:500]}")
            continue
        candidate.quality = {
            "method": RANKING_METHOD,
            "components": {},
            "omitted": [],
            "score": 0.0,
            "meaning": "bounded evidence-grounded estimate; not a probability or semantic judgement",
        }
        candidate.ranking = {
            "method": RANKING_METHOD,
            "base_score": 0.0,
            "score": 0.0,
            "components": {},
            "penalties": [],
            "rank": 0,
            "global": True,
            "rationale": "not yet scored",
            "meaning": "inspectable heuristic estimate; not viral probability or a performance guarantee",
        }
        records.append(candidate)
    if not records:
        diagnostics.append("no candidates supplied; no ranking produced")
        return CandidateRankingResult(diagnostics=diagnostics, parameters=settings.to_dict())

    for index, record in enumerate(records):
        if cancel is not None and cancel():
            diagnostics.append(f"cancelled while scoring candidate {index} of {len(records)}")
            break
        components, omitted = _quality_components(record, settings)
        for name in omitted:
            diagnostics.append(f"{record.candidate_id}: omitted {name}; no supporting signal")
        base = _base_score(components, settings)
        record.quality = {
            "method": RANKING_METHOD,
            "components": components,
            "omitted": omitted,
            "score": _round_score(base),
            "meaning": "bounded evidence-grounded estimate; not a probability or semantic judgement",
        }
        record.ranking = {
            "method": RANKING_METHOD,
            "base_score": _round_score(base),
            "score": _round_score(base),
            "components": components,
            "penalties": [],
            "rank": 0,
            "global": True,
            "rationale": "measured and heuristic components normalised by active weights",
            "meaning": "inspectable heuristic estimate; not viral probability or a performance guarantee",
        }

    kept, discarded, dedup_diagnostics = deduplicate_candidates(records, config=settings.to_dict(), already_isolated=True)
    diagnostics.extend(dedup_diagnostics)
    processed: list[ClipCandidate] = []
    region_buckets: dict[int, list[ClipCandidate]] = {}
    hashes: dict[str, str] = {}
    event_sets: dict[str, frozenset[str]] = {}

    def cached_hash(candidate: ClipCandidate) -> str:
        value = hashes.get(candidate.candidate_id)
        if value is None:
            value = _candidate_hash(candidate)
            hashes[candidate.candidate_id] = value
        return value

    def cached_event_set(candidate: ClipCandidate) -> frozenset[str]:
        value = event_sets.get(candidate.candidate_id)
        if value is None:
            value = frozenset(candidate.event_ids)
            event_sets[candidate.candidate_id] = value
        return value

    for candidate in sorted(kept, key=lambda item: (-item.ranking["base_score"], item.start, item.candidate_id)):
        if cancel is not None and cancel():
            diagnostics.append("cancelled during global ranking; ranked candidates only")
            break
        candidate_region = int(candidate.start // settings.region_seconds)
        nearby: list[ClipCandidate] = []
        for key in (candidate_region - 1, candidate_region, candidate_region + 1):
            nearby.extend(region_buckets.get(key, []))
        penalties: list[dict[str, Any]] = []
        candidate_hash = cached_hash(candidate)
        candidate_events = cached_event_set(candidate)
        for other in nearby:
            other_hash = cached_hash(other)
            if candidate_hash != other_hash:
                continue
            overlap = window_iou(candidate.start, candidate.end, other.start, other.end)
            if overlap >= settings.overlap_iou:
                value = settings.overlap_penalty * overlap
                if candidate_events & cached_event_set(other):
                    value += settings.shared_event_penalty * overlap
                penalties.append(
                    {
                        "kind": "temporal_overlap",
                        "value": _round_score(value),
                        "evidence": f"overlap_iou={_round_score(overlap)} with {other.candidate_id}",
                    }
                )
        crowding = len(region_buckets.get(candidate_region, []))
        if crowding >= settings.region_tolerance:
            value = settings.crowding_penalty * (crowding - settings.region_tolerance + 1)
            penalties.append(
                {
                    "kind": "region_crowding",
                    "value": _round_score(value),
                    "evidence": f"region={candidate_region}, earlier_candidates={crowding}",
                }
            )
        penalty_total = sum(item["value"] for item in penalties)
        final = _clamp(candidate.ranking["base_score"] - penalty_total)
        candidate.ranking["penalties"] = penalties
        candidate.ranking["score"] = _round_score(final)
        candidate.quality["score"] = _round_score(final)
        if candidate.status == CandidateStatus.DISCOVERED.value:
            candidate.status = CandidateStatus.RANKED.value
        processed.append(candidate)
        region_buckets.setdefault(candidate_region, []).append(candidate)
    processed.sort(key=lambda item: (-item.ranking["score"], item.start, item.candidate_id))
    for index, candidate in enumerate(processed, 1):
        candidate.ranking["rank"] = index
    return CandidateRankingResult(
        candidates=processed,
        discarded=sorted(discarded, key=lambda item: item["candidate_id"]),
        diagnostics=sorted(diagnostics),
        parameters=settings.to_dict(),
        evaluated_count=len(records),
    )


def discover_and_rank(
    events: Iterable[Any],
    *,
    discovery_config: Mapping[str, Any] | None = None,
    ranking_config: Mapping[str, Any] | None = None,
    source_identity: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> CandidateRankingResult:
    """Discover windows from events and rank them across the full timeline."""
    discovery: DiscoveryResult = discover_candidates(
        events,
        config=discovery_config,
        source_identity=source_identity,
        cancel=cancel,
    )
    result = build_ranking(discovery.candidates, config=ranking_config, cancel=cancel)
    result.diagnostics = [*discovery.diagnostics, *result.diagnostics]
    return result
