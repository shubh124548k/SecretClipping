"""Adaptive evidence funnel from full coverage to final stage candidates.

This module adds the missing middle of the Stage pipeline. It never skips a
timeline chunk and never rewrites Stage 2-5 evidence. It turns the complete,
unbounded set of discovered windows into a small, evidence-verified set before
the expensive boundary, metadata and transcript passes run:

    A. full timeline evidence coverage (audit only, no removal)
    B. overlap-aware candidate consolidation into clip-length neighborhoods
    C. cheap ranking from already measured evidence
    D. contextual deep verification from cached events and records
    E. adaptive expensive refinement scope (returned to Stage 6)
    F. global, overlap-aware final selection after refinement

There is no forced candidate count and no fixed candidate cap. Neighborhood
width is derived from the requested clip length, and advancement is driven by
measured evidence, verified coverage and temporal non-overlap. Every input
candidate is accounted for with either a representative role or a consolidation
decision in the serializable report.
"""
from __future__ import annotations

import bisect
import copy
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from boundary_refinement import RefinementResult, RefinedCandidate
from candidate_models import CandidateStatus, ClipCandidate, coerce_candidate, window_iou
from candidate_ranking import CandidateRankingResult
from context_events import ContextEvent
from timeline_checkpoint import canonical_hash

FUNNEL_METHOD = "evidence_grounded_funnel-v1"
POSITIVE_RECORD_STATUSES = frozenset({"ok", "degraded"})
UNCERTAIN_EVENT_STATUSES = frozenset({"uncertain", "incomplete"})
BAD_COVERAGE_STATUSES = frozenset({"unavailable", "incomplete"})
# A short run of timed words is real evidence, but weaker than a measured
# audio/visual record. Keep it conservative and visibly lower-confidence.
TRANSCRIPT_SUPPORT_MIN_WORDS = 3
TRANSCRIPT_SUPPORT_SCORE_FACTOR = 0.6

Progress = Callable[[float, str], None]
Cancel = Callable[[], bool]


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if number == number and abs(number) != float("inf") else float(default)


def _round(value: float) -> float:
    return round(_finite(value), 6)


def _notify(progress: Progress | None, fraction: float, message: str) -> None:
    if progress is None:
        return
    progress(max(0.0, min(1.0, float(fraction))), str(message))


def _quantiles(values: Sequence[float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(float(item) for item in values)
    result: dict[str, float] = {}
    for label, fraction in (
        ("min", 0.0),
        ("p25", 0.25),
        ("median", 0.5),
        ("p75", 0.75),
        ("p95", 0.95),
        ("max", 1.0),
    ):
        position = fraction * (len(ordered) - 1)
        low = int(position)
        high = min(len(ordered) - 1, low + 1)
        weight = position - low
        result[label] = _round(ordered[low] * (1.0 - weight) + ordered[high] * weight)
    return result


@dataclass
class FunnelConfig:
    """Validated, evidence-driven funnel parameters.

    Defaults are derived from the clip length and the measured score
    distribution; none of them is a candidate quota.
    """

    enabled: bool = True
    spacing_factor: float = 0.5
    min_spacing_seconds: float = 5.0
    selection_overlap: float = 0.35
    include_uncertain: bool = True

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any] | None,
        *,
        clip_length: float,
    ) -> FunnelConfig:
        values: dict[str, Any] = {}
        if isinstance(data, Mapping):
            values = dict(data)
        try:
            config = cls(
                enabled=bool(values.get("enabled", cls.enabled)),
                spacing_factor=float(values.get("spacing_factor", cls.spacing_factor)),
                min_spacing_seconds=float(values.get("min_spacing_seconds", cls.min_spacing_seconds)),
                selection_overlap=float(values.get("selection_overlap", cls.selection_overlap)),
                include_uncertain=bool(values.get("include_uncertain", cls.include_uncertain)),
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid funnel configuration: {exc}") from exc
        if not 0.0 < config.spacing_factor <= 1.0:
            raise ValueError("funnel spacing_factor must be in (0, 1]")
        if config.min_spacing_seconds < 0:
            raise ValueError("funnel min_spacing_seconds cannot be negative")
        if not 0.0 <= config.selection_overlap < 1.0:
            raise ValueError("funnel selection_overlap must be in [0, 1)")
        length = _finite(clip_length)
        if length <= 0:
            raise ValueError("funnel requires a positive clip length")
        return config

    def to_dict(self, *, spacing_seconds: float) -> dict[str, Any]:
        return {
            "method": FUNNEL_METHOD,
            "enabled": bool(self.enabled),
            "spacing_factor": _round(self.spacing_factor),
            "min_spacing_seconds": _round(self.min_spacing_seconds),
            "spacing_seconds": _round(spacing_seconds),
            "selection_overlap": _round(self.selection_overlap),
            "include_uncertain": bool(self.include_uncertain),
            "candidate_quota": None,
        }


@dataclass
class FunnelResult:
    """Serializable funnel output with the documents needed by later stages."""

    candidates: list[Any] = field(default_factory=list)
    refinement: RefinementResult | None = None
    report: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        result = copy.deepcopy(self.report)
        result["candidate_count"] = len(self.candidates)
        return result


@dataclass
class _Neighborhood:
    """One clip-length evidence neighborhood and all candidates mapped to it."""

    representative: ClipCandidate
    member_ids: list[str]

    @classmethod
    def create(cls, candidate: ClipCandidate) -> _Neighborhood:
        return cls(representative=copy.deepcopy(candidate), member_ids=[candidate.candidate_id])

    @property
    def center(self) -> float:
        return (self.representative.start + self.representative.end) / 2.0

    def absorb(self, candidate: ClipCandidate) -> None:
        """Keep all provenance in the audit without mutating candidate identity."""
        self.member_ids.append(candidate.candidate_id)
        refs = self.representative.relationships.setdefault("funnel_consolidation_refs", [])
        if not isinstance(refs, list):
            refs = []
            self.representative.relationships["funnel_consolidation_refs"] = refs
        seen = {
            (str(item.get("record_id", "")), str(item.get("evidence_type", "")), str(item.get("chunk_id", "")))
            for item in refs
            if isinstance(item, Mapping)
        }
        for raw in candidate.evidence_refs:
            if not isinstance(raw, Mapping):
                continue
            key = (
                str(raw.get("record_id", "")),
                str(raw.get("evidence_type", "")),
                str(raw.get("chunk_id", "")),
            )
            if not key[0] or key in seen:
                continue
            seen.add(key)
            refs.append(dict(raw))

    def finalize(self) -> ClipCandidate:
        representative = self.representative
        members = sorted(self.member_ids)
        funnel = dict(representative.relationships.get("funnel") or {})
        funnel.update(
            {
                "stage": "B",
                "neighborhood_id": canonical_hash(members),
                "member_count": len(members),
                "consolidated_count": max(0, len(members) - 1),
                "member_id_digest": canonical_hash(members),
            }
        )
        representative.relationships["funnel"] = funnel
        return representative.validate()


class CandidateFunnel:
    """Stateful A-F funnel; ``prepare`` runs A-D and ``finalize`` runs F."""

    def __init__(
        self,
        *,
        events: Iterable[Any] = (),
        evidence_records: Iterable[Any] = (),
        transcript_words: Iterable[Any] | None = None,
        source_duration: Any = None,
        clip_length: float,
        target_count: int | None = None,
        config: Mapping[str, Any] | None = None,
        progress: Progress | None = None,
        cancel: Cancel | None = None,
    ) -> None:
        self.config = FunnelConfig.from_mapping(config, clip_length=clip_length)
        self.spacing_seconds = max(
            self.config.min_spacing_seconds,
            _finite(clip_length) * self.config.spacing_factor,
        )
        self.duration = _finite(source_duration)
        self.progress = progress
        self.cancel = cancel
        self.words = [dict(item) for item in (transcript_words or ()) if isinstance(item, Mapping)]
        self.diagnostics: list[str] = []
        self.report: dict[str, Any] = {
            "method": FUNNEL_METHOD,
            "enabled": True,
            "config": self.config.to_dict(spacing_seconds=self.spacing_seconds),
            "target_count": target_count,
            "stages": {},
            "diagnostics": self.diagnostics,
        }
        self.events: list[ContextEvent] = []
        self.event_index: dict[str, ContextEvent] = {}
        for index, raw in enumerate(events or ()):
            try:
                if isinstance(raw, ContextEvent):
                    event = copy.deepcopy(raw).validate()
                elif isinstance(raw, Mapping):
                    event = ContextEvent.from_dict(raw)
                else:
                    raise TypeError("event must be a ContextEvent or an event object")
            except (TypeError, ValueError) as exc:
                self.diagnostics.append(f"ignored invalid funnel event at index {index}: {str(exc)[:300]}")
                continue
            self.events.append(event)
            self.event_index[event.event_id] = event
        self.records: list[dict[str, Any]] = []
        self.record_index: dict[str, dict[str, Any]] = {}
        for index, raw in enumerate(evidence_records or ()):
            if not isinstance(raw, Mapping):
                self.diagnostics.append(f"ignored invalid funnel evidence at index {index}")
                continue
            record = dict(raw)
            self.records.append(record)
            record_id = str(record.get("record_id", ""))
            if record_id:
                self.record_index[record_id] = record
        self.regions = self._build_regions()
        self._region_starts = [item["start"] for item in self.regions]
        self._d_info: dict[str, dict[str, Any]] = {}
        self._accepted_region_ids: set[str] = set()
        self._prepared: list[ClipCandidate] = []

    def _build_regions(self) -> list[dict[str, Any]]:
        regions: list[dict[str, Any]] = []
        seen: set[tuple[str, float, float]] = set()
        for record in self.records:
            chunk = str(record.get("chunk_id", ""))
            start = _finite(record.get("core_start", record.get("start")))
            end = _finite(record.get("core_end", record.get("end")))
            if end <= start:
                continue
            key = (chunk, _round(start), _round(end))
            if key in seen:
                continue
            seen.add(key)
            regions.append(
                {
                    "region_id": canonical_hash(key),
                    "chunk_id": chunk,
                    "start": _round(start),
                    "end": _round(end),
                }
            )
        regions.sort(key=lambda item: (item["start"], item["end"], item["region_id"]))
        if not regions and self.duration > 0:
            regions.append(
                {
                    "region_id": canonical_hash(("source", 0.0, _round(self.duration))),
                    "chunk_id": "source",
                    "start": 0.0,
                    "end": _round(self.duration),
                }
            )
        return regions

    def _region_for(self, moment: float) -> str:
        if not self.regions:
            return ""
        position = bisect.bisect_right(self._region_starts, moment) - 1
        if position < 0:
            return self.regions[0]["region_id"]
        return self.regions[position]["region_id"]

    def _region_counts(self, candidates: Sequence[ClipCandidate]) -> dict[str, int]:
        counts = {str(item["region_id"]): 0 for item in self.regions}
        for candidate in candidates:
            region_id = self._region_for((candidate.start + candidate.end) / 2.0)
            if region_id in counts:
                counts[region_id] += 1
        return counts

    @staticmethod
    def _score(candidate: ClipCandidate) -> float:
        score = candidate.ranking.get("score")
        if not isinstance(score, (int, float)):
            score = candidate.quality.get("score")
        return _finite(score)

    def _candidates_from(self, ranked: Any) -> list[ClipCandidate]:
        if isinstance(ranked, CandidateRankingResult):
            source: Any = ranked.candidates
        elif isinstance(ranked, Mapping) and "candidates" in ranked:
            source = ranked["candidates"]
        elif isinstance(ranked, (ClipCandidate, Mapping)):
            source = [ranked]
        elif isinstance(ranked, Iterable) and not isinstance(ranked, (str, bytes)):
            source = list(ranked)
        else:
            raise TypeError("funnel requires ranked candidates or a ranking result")
        result: list[ClipCandidate] = []
        for index, raw in enumerate(source):
            if self.cancel is not None and self.cancel():
                self.diagnostics.append(f"cancelled while reading funnel candidate {index}")
                break
            try:
                candidate = coerce_candidate(raw)
            except (TypeError, ValueError) as exc:
                self.diagnostics.append(f"ignored invalid funnel candidate at index {index}: {str(exc)[:300]}")
                continue
            if candidate.status == CandidateStatus.DISCARDED.value:
                continue
            result.append(candidate)
        return result

    def _consolidate(self, candidates: Sequence[ClipCandidate]) -> list[_Neighborhood]:
        ordered = sorted(
            candidates,
            key=lambda item: (-self._score(item), item.start, item.end, item.candidate_id),
        )
        neighborhoods: list[_Neighborhood] = []
        centers: list[float] = []
        by_center: dict[float, _Neighborhood] = {}
        for candidate in ordered:
            center = (candidate.start + candidate.end) / 2.0
            position = bisect.bisect_left(centers, center)
            match: _Neighborhood | None = None
            for index in (position - 1, position):
                if 0 <= index < len(centers) and abs(centers[index] - center) < self.spacing_seconds:
                    found = by_center[centers[index]]
                    if match is None or self._score(found.representative) > self._score(match.representative):
                        match = found
            if match is None:
                match = _Neighborhood.create(candidate)
                neighborhoods.append(match)
                by_center[center] = match
                bisect.insort(centers, center)
            else:
                match.absorb(candidate)
        return [item.finalize() for item in neighborhoods]

    def _all_refs(self, candidate: ClipCandidate) -> list[dict[str, Any]]:
        refs: dict[tuple[str, str, str], dict[str, Any]] = {}
        raw_refs: list[Any] = list(candidate.evidence_refs)
        extra = candidate.relationships.get("funnel_consolidation_refs")
        if isinstance(extra, list):
            raw_refs.extend(extra)
        for raw in raw_refs:
            if not isinstance(raw, Mapping):
                continue
            key = (
                str(raw.get("record_id", "")),
                str(raw.get("evidence_type", "")),
                str(raw.get("chunk_id", "")),
            )
            if not key[0]:
                continue
            refs.setdefault(key, dict(raw))
        return list(refs.values())

    def _transcript_count(self, candidate: ClipCandidate) -> int:
        if not self.words:
            return 0
        count = 0
        for word in self.words:
            start = _finite(word.get("start"))
            end = _finite(word.get("end"))
            if end > start and start < candidate.end and end > candidate.start and str(word.get("text", "")).strip():
                count += 1
        return count

    def _verify(self, candidate: ClipCandidate) -> dict[str, Any]:
        refs = self._all_refs(candidate)
        positive: list[dict[str, Any]] = []
        for ref in refs:
            record_id = str(ref.get("record_id", ""))
            record = self.record_index.get(record_id)
            status = str(record.get("status", ref.get("status", ""))) if record else str(ref.get("status", ""))
            if status in POSITIVE_RECORD_STATUSES:
                positive.append(ref)
        events = [self.event_index[item] for item in candidate.event_ids if item in self.event_index]
        signals = sorted({str(ref.get("evidence_type", "")) for ref in positive if ref.get("evidence_type")})
        coverage = {
            str(event.coverage.get("status", "verified"))
            for event in events
            if isinstance(event.coverage, Mapping)
        }
        coverage.discard("")
        bad_coverage = bool(coverage & BAD_COVERAGE_STATUSES)
        uncertain_events = sum(1 for event in events if event.status in UNCERTAIN_EVENT_STATUSES)
        transcript_words = self._transcript_count(candidate)
        base = self._score(candidate)
        support = min(1.0, len(positive) / 4.0)
        diversity = min(1.0, len(signals) / 2.0)
        continuity = min(1.0, len(events) / 3.0)
        score = _finite(base + 0.04 * support + 0.03 * diversity + 0.03 * continuity)
        reasons: list[str] = []
        if not positive:
            if transcript_words >= TRANSCRIPT_SUPPORT_MIN_WORDS:
                status = "uncertain"
                score = _round(_finite(score) * TRANSCRIPT_SUPPORT_SCORE_FACTOR)
                reasons.append("timed transcript words support this window; measured evidence unavailable")
            else:
                status = "unsupported"
                reasons.append("no positive evidence record supports this window")
        elif not events:
            status = "uncertain"
            reasons.append("no bounded context event supports this window")
        elif bad_coverage:
            status = "uncertain"
            reasons.append("supporting event coverage is incomplete or unavailable")
        elif len(signals) < 1:
            status = "uncertain"
            reasons.append("positive evidence has no usable signal type")
        else:
            status = "verified"
            reasons.append("verified coverage with positive measured evidence")
        if uncertain_events and status == "verified":
            reasons.append(f"{uncertain_events} supporting event(s) are uncertain")
        if transcript_words:
            reasons.append(f"{transcript_words} timed transcript word(s) in window")
        return {
            "status": status,
            "score": _round(score),
            "base_score": _round(base),
            "positive_record_count": len(positive),
            "signal_types": signals,
            "event_count": len(events),
            "coverage_statuses": sorted(coverage),
            "uncertain_event_count": uncertain_events,
            "transcript_word_count": transcript_words,
            "region_id": self._region_for((candidate.start + candidate.end) / 2.0),
            "reasons": reasons,
        }

    def prepare(self, ranked: Any) -> FunnelResult:
        """Run Stages A-D and return the evidence-verified refinement scope."""
        candidates = self._candidates_from(ranked)
        region_counts = self._region_counts(candidates)
        records_by_status: dict[str, int] = {}
        for record in self.records:
            key = str(record.get("status", "unknown"))
            records_by_status[key] = records_by_status.get(key, 0) + 1
        self.report["stages"]["A"] = {
            "name": "full_timeline_evidence_coverage",
            "region_count": len(self.regions),
            "regions": copy.deepcopy(self.regions),
            "candidate_counts_by_region": region_counts,
            "evidence_record_count": len(self.records),
            "record_statuses": records_by_status,
            "event_count": len(self.events),
            "candidate_count": len(candidates),
            "skipped_candidates": False,
        }
        _notify(self.progress, 0.66, f"Stage A: verified {len(self.regions)} full-timeline evidence regions")

        neighborhoods = self._consolidate(candidates)
        member_counts = [
            int((item.relationships.get("funnel") or {}).get("member_count", 1))
            for item in neighborhoods
        ]
        consolidated = sum(max(0, count - 1) for count in member_counts)
        if len(candidates) != len(neighborhoods) + consolidated:
            raise ValueError("funnel consolidation did not account for every candidate")
        self.report["stages"]["B"] = {
            "name": "overlap_aware_consolidation",
            "input_candidates": len(candidates),
            "neighborhoods": len(neighborhoods),
            "consolidated_candidates": consolidated,
            "spacing_seconds": _round(self.spacing_seconds),
            "max_members_in_one_neighborhood": max(member_counts, default=0),
            "accounted_candidates": len(neighborhoods) + consolidated,
            "skipped_candidates": False,
        }
        _notify(
            self.progress,
            0.69,
            f"Stage B: consolidated {len(candidates)} windows into {len(neighborhoods)} evidence neighborhoods",
        )

        cheap: list[tuple[float, ClipCandidate]] = []
        for candidate in neighborhoods:
            score = self._score(candidate)
            funnel = dict(candidate.relationships.get("funnel") or {})
            funnel["stage"] = "C"
            funnel["cheap_score"] = _round(score)
            candidate.relationships["funnel"] = funnel
            cheap.append((score, candidate))
        cheap.sort(key=lambda item: (-item[0], item[1].start, item[1].candidate_id))
        for position, (_, candidate) in enumerate(cheap, 1):
            funnel = dict(candidate.relationships.get("funnel") or {})
            funnel["cheap_rank"] = position
            candidate.relationships["funnel"] = funnel
        self.report["stages"]["C"] = {
            "name": "cheap_evidence_ranking",
            "ranked_candidates": len(cheap),
            "score_quantiles": _quantiles([item[0] for item in cheap]),
            "method": "existing global ranking components; no repeated signal extraction",
        }
        _notify(self.progress, 0.71, f"Stage C: cheap-ranked {len(cheap)} consolidated candidates")

        accepted: list[ClipCandidate] = []
        deferred: dict[str, int] = {}
        status_counts: dict[str, int] = {}
        processed = 0
        for _, candidate in cheap:
            if self.cancel is not None and self.cancel():
                self.diagnostics.append("cancelled during contextual verification")
                break
            processed += 1
            info = self._verify(candidate)
            funnel = dict(candidate.relationships.get("funnel") or {})
            funnel["stage"] = "D"
            funnel["deep_verification"] = info
            candidate.relationships["funnel"] = funnel
            self._d_info[candidate.candidate_id] = info
            status_counts[info["status"]] = status_counts.get(info["status"], 0) + 1
            if info["status"] == "verified":
                accepted.append(candidate)
            elif info["status"] == "uncertain" and self.config.include_uncertain and (
                info["positive_record_count"] > 0
                or info["transcript_word_count"] >= TRANSCRIPT_SUPPORT_MIN_WORDS
            ):
                accepted.append(candidate)
            else:
                reason = info["status"]
                deferred[reason] = deferred.get(reason, 0) + 1
        accepted_regions = {self._d_info[item.candidate_id]["region_id"] for item in accepted}
        self._accepted_region_ids = set(accepted_regions)
        regions_with_candidates = {key for key, value in region_counts.items() if value > 0}
        region_fairness_retained = 0
        for region_id in sorted(regions_with_candidates - accepted_regions):
            fallback = next(
                (
                    candidate
                    for _, candidate in cheap
                    if self._d_info.get(candidate.candidate_id, {}).get("region_id") == region_id
                ),
                None,
            )
            if fallback is None:
                continue
            info = dict(self._d_info[fallback.candidate_id])
            previous_status = str(info["status"])
            info["region_representative"] = True
            if info["status"] == "unsupported":
                info["status"] = "uncertain"
                info["score"] = _round(_finite(info.get("score")) * 0.5)
                info["reasons"] = [
                    *info["reasons"],
                    "retained as the only representative of a covered region with reduced confidence",
                ]
                if previous_status in deferred:
                    deferred[previous_status] -= 1
                    if deferred[previous_status] <= 0:
                        deferred.pop(previous_status, None)
                status_counts[previous_status] = status_counts.get(previous_status, 1) - 1
                if status_counts[previous_status] <= 0:
                    status_counts.pop(previous_status, None)
            self._d_info[fallback.candidate_id] = info
            funnel = dict(fallback.relationships.get("funnel") or {})
            funnel["deep_verification"] = info
            fallback.relationships["funnel"] = funnel
            accepted.append(fallback)
            accepted_regions.add(region_id)
            status_counts[info["status"]] = status_counts.get(info["status"], 0) + 1
            region_fairness_retained += 1
            self.diagnostics.append(f"retained region representative {region_id} with the best available evidence")
        self._accepted_region_ids = accepted_regions
        accepted.sort(key=lambda item: (-self._d_info[item.candidate_id]["score"], item.start, item.candidate_id))
        self._prepared = accepted
        self.report["stages"]["D"] = {
            "name": "contextual_deep_verification",
            "input_candidates": len(cheap),
            "processed_candidates": processed,
            "unprocessed_candidates": len(cheap) - processed,
            "cancelled": bool(self.cancel is not None and self.cancel()),
            "accepted_candidates": len(accepted),
            "status_counts": status_counts,
            "deferred_by_reason": deferred,
            "regions_with_candidates": len(regions_with_candidates),
            "regions_with_accepted_candidates": len(accepted_regions),
            "region_fairness_retained": region_fairness_retained,
            "verification_basis": "cached Stage 2-4 records, events and timed transcript words only",
        }
        _notify(self.progress, 0.74, f"Stage D: context-verified {len(accepted)} candidates for boundary refinement")
        self.report["diagnostics"] = sorted(set(self.diagnostics))
        return FunnelResult(candidates=accepted, report=self.report)

    def _info_for_refinement(self, item: RefinedCandidate) -> dict[str, Any]:
        info = self._d_info.get(item.candidate_id)
        if isinstance(info, Mapping):
            return dict(info)
        original = item.original_candidate
        funnel = original.get("relationships", {}).get("funnel") if isinstance(original, Mapping) else None
        if isinstance(funnel, Mapping) and isinstance(funnel.get("deep_verification"), Mapping):
            return dict(funnel["deep_verification"])
        return {
            "status": "uncertain",
            "score": _finite(item.provenance.get("ranking_score")),
            "region_id": self._region_for((item.start + item.end) / 2.0),
            "positive_record_count": 0,
            "reasons": ["verification provenance unavailable; retained globally with reduced priority"],
        }

    def finalize(self, refined: RefinementResult) -> FunnelResult:
        """Run Stage F globally over refined candidates; no count quota is used."""
        if not isinstance(refined, RefinementResult):
            raise TypeError("funnel finalize requires a RefinementResult")
        ranked_items: list[tuple[float, RefinedCandidate, dict[str, Any]]] = []
        for item in refined.candidates:
            info = self._info_for_refinement(item)
            if info.get("status") == "unsupported" and not info.get("region_representative"):
                continue
            ranked_items.append((_finite(info.get("score")), item, info))
        ranked_items.sort(key=lambda entry: (-entry[0], entry[1].start, entry[1].candidate_id))

        chosen: list[RefinedCandidate] = []
        chosen_infos: list[dict[str, Any]] = []
        overlap_deferred = 0
        processed = 0
        for _, item, info in ranked_items:
            if self.cancel is not None and self.cancel():
                self.diagnostics.append("cancelled during global final selection")
                break
            processed += 1
            if any(
                window_iou(item.start, item.end, existing.start, existing.end) > self.config.selection_overlap
                for existing in chosen
            ):
                overlap_deferred += 1
                continue
            chosen.append(item)
            chosen_infos.append(info)

        selected_regions = {str(info.get("region_id", "")) for info in chosen_infos}
        fairness_added = 0
        for region_id in sorted(self._accepted_region_ids - selected_regions):
            candidates = [
                entry for entry in ranked_items if str(entry[2].get("region_id", "")) == region_id
            ]
            for _, item, info in candidates:
                if any(
                    window_iou(item.start, item.end, existing.start, existing.end) > self.config.selection_overlap
                    for existing in chosen
                ):
                    continue
                chosen.append(item)
                chosen_infos.append(info)
                fairness_added += 1
                self.diagnostics.append(f"global selection retained one distinct finalist from region {region_id}")
                break

        paired = list(zip(chosen, chosen_infos, strict=False))
        paired.sort(key=lambda entry: (-_finite(entry[1].get("score")), entry[0].start, entry[0].candidate_id))
        chosen = [item for item, _ in paired]
        chosen_infos = [info for _, info in paired]
        changed = sum(
            1 for item in chosen if any(adjustment.status == "applied" for adjustment in item.boundary_adjustments)
        )
        selected_refinement = RefinementResult(
            candidates=copy.deepcopy(chosen),
            diagnostics=sorted(set(self.diagnostics)),
            parameters=dict(refined.parameters),
            evaluated_count=len(chosen),
            changed_count=changed,
            unchanged_count=len(chosen) - changed,
            cancelled=bool(refined.cancelled),
        )
        region_counts = {str(item["region_id"]): 0 for item in self.regions}
        for item, info in zip(chosen, chosen_infos, strict=False):
            region_id = str(info.get("region_id", ""))
            if region_id in region_counts:
                region_counts[region_id] += 1
        self.report["stages"]["F"] = {
            "name": "global_final_selection",
            "refined_candidates": len(refined.candidates),
            "selected_candidates": len(chosen),
            "processed_candidates": processed,
            "unprocessed_candidates": len(ranked_items) - processed,
            "cancelled": bool(refined.cancelled) or bool(self.cancel is not None and self.cancel()),
            "overlap_deferred": overlap_deferred,
            "region_fairness_retained": fairness_added,
            "selection_overlap": _round(self.config.selection_overlap),
            "final_region_counts": region_counts,
            "regions_without_final_candidates": sorted(
                key for key, value in region_counts.items() if value == 0 and key in self._accepted_region_ids
            ),
            "changed_boundaries": changed,
            "candidate_quota": None,
        }
        self.report["diagnostics"] = sorted(set(self.diagnostics))
        _notify(self.progress, 0.82, f"Stage F: selected {len(chosen)} globally distinct final candidates")
        return FunnelResult(candidates=chosen, refinement=selected_refinement, report=self.report)
