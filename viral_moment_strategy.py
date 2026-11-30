"""Distinct local discovery and ranking strategy for Best Viral Moments.

This is not a reweighting of Strong Moment. It discovers transcript beat arcs
across the whole source, attaches the surrounding setup and payoff, links them
to measured Stage 2-4 evidence and ranks every window globally. All inputs are
local transcript words and existing evidence records/context events. Scores are
bounded inspection aids, not probabilities or claims about future performance.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import candidate_discovery
import candidate_ranking
from translit import to_hinglish
from candidate_models import CandidateStatus, ClipCandidate
from timeline import finite_decimal
from timeline_checkpoint import canonical_hash

STRATEGY = "best_viral_moments-v1"
DISCOVERY_METHOD = "transcript_beat_arcs-v1"
RANKING_METHOD = candidate_ranking.RANKING_METHOD + "+" + STRATEGY
BEAT_BASIS = "transcript_beat_arc"

POSITIVE_RECORD_STATUSES = frozenset({"ok", "degraded"})
AUDIO_SIGNALS = frozenset({"audio_peak", "audio_level_change", "audio_activity"})
VISUAL_SIGNALS = frozenset({"visual_scene_change", "visual_activity"})

# These are lexical cues in the words that actually occur in the transcript.
# They mark possible setup, reaction, suspense, reveal, humour, drama or
# insight; they do not assign meaning that the speaker did not express.
CUE_WORDS: dict[str, frozenset[str]] = {
    "setup": frozenset({"first", "before", "when", "because", "imagine", "start", "started", "originally", "pehle", "pahle", "shuru", "shuruat", "chalo"}),
    "tension": frozenset({"but", "wait", "suddenly", "wrong", "stuck", "danger", "finally", "lekin", "achanak", "galti", "phas", "phasa", "ruko", "sambhal", "khatra", "darr"}),
    "reaction": frozenset({"wow", "no", "haha", "hahaha", "lol", "omg", "seriously", "really", "sach", "pakka", "arey", "arre", "yaar", "bhai", "jhakaas", "zabardast", "badhiya"}),
    "reveal": frozenset({"actually", "turns", "found", "finally", "secret", "pata", "mil", "mila", "asli", "sach", "reveal", "sahi"}),
    "humour": frozenset({"funny", "joke", "laugh", "haha", "hahaha", "lol", "mast", "hasa", "hansi", "mazaak", "maza"}),
    "drama": frozenset({"police", "pulis", "chase", "crash", "fight", "argument", "fire", "emergency", "gaadi", "chakka", "goli", "dhamaka", "blast", "bhaag", "bhago", "bachao"}),
    "insight": frozenset({"honestly", "truth", "lesson", "reason", "sach", "seekh", "matlab", "samajh"}),
}
CUE_WEIGHTS: dict[str, float] = {
    "setup": 1.0,
    "tension": 1.2,
    "reaction": 1.1,
    "reveal": 1.3,
    "humour": 1.0,
    "drama": 1.1,
    "insight": 0.9,
}
HOOK_CUES = frozenset({"setup", "tension", "reaction"})
PAYOFF_CUES = frozenset({"reveal", "humour", "drama", "insight"})
STRATEGY_WEIGHTS: dict[str, float] = {
    "transcript_beat": 0.20,
    "setup_payoff": 0.16,
    "reaction_audio": 0.12,
    "visual_reaction": 0.12,
    "context_completeness": 0.14,
    "hook_retention": 0.12,
    "natural_boundary": 0.06,
    "timeline_coverage": 0.08,
}
STRATEGY_INFLUENCE = 0.30
BEAT_GAP_SECONDS = 12.0
MAX_BEAT_SECONDS = 30.0
WORD_CONTEXT_BEFORE = 4
WORD_CONTEXT_AFTER = 11
CONTEXT_SECONDS = 4.0
BOUNDARY_SNAP_SECONDS = 1.5


@dataclass(frozen=True)
class Beat:
    """One bounded transcript beat assembled from observed cue words."""

    start: float
    end: float
    text: str
    tags: tuple[str, ...]
    terms: tuple[str, ...]
    strength: float
    index: int


def _finite(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _round(value: float) -> float:
    return round(value, 6)


def _component(value: float, basis: str, evidence: Sequence[str], reason: str) -> dict[str, Any]:
    return {
        "value": _round(_clamp(value)),
        "basis": basis,
        "evidence": sorted(str(item) for item in evidence),
        "reason": reason,
    }


def _token(text: Any) -> str:
    raw = str(text or "").casefold()
    # Match Devanagari and Roman Hinglish with the same cue lexicon without
    # rewriting the stored word or its timestamp.
    if any("\u0900" <= char <= "\u097f" for char in raw):
        raw = to_hinglish(raw)
    return "".join(char for char in raw if char.isalnum() or char == "'").strip("'")


def _tags_for_token(token: str) -> tuple[str, ...]:
    if not token:
        return ()
    return tuple(sorted(name for name, terms in CUE_WORDS.items() if token in terms))


def _coerce_words(words: Iterable[Any] | None, source_duration: float) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for raw in words or ():
        if not isinstance(raw, Mapping):
            continue
        try:
            start = _finite(raw.get("start"), "transcript.start")
            end = _finite(raw.get("end"), "transcript.end")
        except (TypeError, ValueError):
            continue
        text = str(raw.get("text", "")).strip()
        if end <= start or not text:
            continue
        if start < 0 or (source_duration > 0 and start >= source_duration):
            continue
        if source_duration > 0:
            end = min(end, source_duration)
        if end <= start:
            continue
        cleaned.append({"start": _round(start), "end": _round(end), "text": text})
    cleaned.sort(key=lambda item: (item["start"], item["end"], item["text"]))
    return cleaned


def build_beats(
    words: Sequence[Mapping[str, Any]],
    *,
    source_duration: float,
    length: float,
    gap_seconds: float = BEAT_GAP_SECONDS,
) -> list[Beat]:
    """Group observed transcript cue words into bounded beat arcs."""
    if not words:
        return []
    max_beat = min(MAX_BEAT_SECONDS, max(1.0, length))
    hits: list[tuple[int, str, tuple[str, ...]]] = []
    for index, word in enumerate(words):
        token = _token(word.get("text"))
        tags = _tags_for_token(token)
        if tags:
            hits.append((index, token, tags))
    if not hits:
        return []

    clusters: list[list[tuple[int, str, tuple[str, ...]]]] = []
    current: list[tuple[int, str, tuple[str, ...]]] = []
    for hit in hits:
        if current:
            previous = words[current[-1][0]]
            gap = float(words[hit[0]]["start"]) - float(previous["end"])
            span = float(words[hit[0]]["start"]) - float(words[current[0][0]]["start"])
            if gap <= gap_seconds and span <= max_beat:
                current.append(hit)
                continue
            clusters.append(current)
        current = [hit]
    if current:
        clusters.append(current)

    beats: list[Beat] = []
    for index, cluster in enumerate(clusters):
        cluster_start = float(words[cluster[0][0]]["start"])
        cluster_end = float(words[cluster[-1][0]]["end"])
        first = cluster[0][0]
        while (
            first > 0
            and cluster[0][0] - first < WORD_CONTEXT_BEFORE
            and cluster_start - float(words[first - 1]["start"]) <= CONTEXT_SECONDS
        ):
            first -= 1
        last = cluster[-1][0]
        while (
            last + 1 < len(words)
            and last + 1 - cluster[-1][0] < WORD_CONTEXT_AFTER
            and float(words[last + 1]["end"]) - cluster_end <= CONTEXT_SECONDS
        ):
            last += 1
        span = words[first : last + 1]
        if not span:
            continue
        tags = sorted({tag for _, _, item_tags in cluster for tag in item_tags})
        terms = sorted({term for _, term, _ in cluster})
        weight = sum(max(CUE_WEIGHTS[tag] for tag in item_tags) for _, _, item_tags in cluster)
        density = _clamp(len(span) / max(1.0, WORD_CONTEXT_BEFORE + WORD_CONTEXT_AFTER + 1))
        strength = _clamp(0.25 + 0.10 * weight + 0.20 * density)
        text = " ".join(str(item.get("text", "")).strip() for item in span if str(item.get("text", "")).strip())
        beat = Beat(
            start=_round(float(span[0]["start"])),
            end=_round(float(span[-1]["end"])),
            text=text[:600],
            tags=tuple(tags),
            terms=tuple(terms),
            strength=_round(strength),
            index=index,
        )
        if beat.end > beat.start:
            beats.append(beat)
    return beats


def _bounded_window(
    beat: Beat,
    words: Sequence[Mapping[str, Any]],
    *,
    min_len: float,
    max_len: float,
    source_duration: float,
) -> tuple[float, float, bool]:
    """Place a beat inside a natural, bounded source window."""
    if max_len <= 0:
        return beat.start, beat.end, False
    ceiling = min(max_len, source_duration) if source_duration > 0 else max_len
    if ceiling <= 0:
        ceiling = max_len
    floor = min(min_len, ceiling)
    desired = min(ceiling, max(floor, (beat.end - beat.start) * 2.2, ceiling * 0.70))
    center = (beat.start + beat.end) / 2.0
    if source_duration > 0:
        start = max(0.0, min(center - desired / 2.0, source_duration - desired))
    else:
        start = max(0.0, center - desired / 2.0)
    end = start + desired
    if end <= beat.end:
        end = min(beat.end + 0.25, start + ceiling)
    if start >= beat.start:
        start = max(0.0, beat.start - 0.25)

    snapped_start = start
    snapped_end = end
    for word in words:
        word_start = float(word["start"])
        word_end = float(word["end"])
        if word_start <= start and start - word_start <= BOUNDARY_SNAP_SECONDS:
            snapped_start = word_start
        if word_end >= end and word_end - end <= BOUNDARY_SNAP_SECONDS:
            snapped_end = word_end
    if snapped_start > beat.start:
        snapped_start = beat.start
    if snapped_end < beat.end:
        snapped_end = beat.end
    if 0 < snapped_end - snapped_start <= ceiling + 1e-6:
        if source_duration <= 0 or snapped_end <= source_duration + 1e-6:
            start, end = snapped_start, snapped_end
    return _round(start), _round(end), not (start == snapped_start and end == snapped_end)


def _record_document(record: Any) -> dict[str, Any]:
    if isinstance(record, Mapping):
        return dict(record)
    to_dict = getattr(record, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if isinstance(result, Mapping):
            return dict(result)
    return {}


def _record_refs(records: Iterable[Any], start: float, end: float) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for raw in records:
        doc = _record_document(raw)
        evidence_type = str(doc.get("evidence_type", ""))
        if evidence_type not in ("audio", "visual"):
            continue
        record_id = str(doc.get("record_id", ""))
        chunk_id = str(doc.get("chunk_id", ""))
        if not record_id or not chunk_id:
            continue
        try:
            rec_start = _finite(doc.get("start"), "record.start")
            rec_end = _finite(doc.get("end"), "record.end")
        except (TypeError, ValueError):
            continue
        if rec_end <= rec_start or rec_end <= start or rec_start >= end:
            continue
        status = str(doc.get("status", "unknown"))
        refs.append(
            {
                "record_id": record_id,
                "evidence_type": evidence_type,
                "chunk_id": chunk_id,
                "status": status,
                "positive": status in POSITIVE_RECORD_STATUSES,
            }
        )
    refs.sort(key=lambda item: (item["record_id"], item["evidence_type"]))
    return refs


def _coerce_events(events: Iterable[Any], diagnostics: list[str]) -> list[Any]:
    result: list[Any] = []
    for index, raw in enumerate(events):
        try:
            event = candidate_discovery.coerce_event(raw)
        except (TypeError, ValueError) as exc:
            diagnostics.append(f"ignored invalid event at index {index}: {str(exc)[:300]}")
            continue
        if event.end > event.start:
            result.append(event)
    result.sort(key=lambda item: (item.start, item.end, item.event_id))
    return result


def _linked_events(
    events: Sequence[Any], start: float, end: float
) -> tuple[list[Any], str]:
    overlapping = [event for event in events if event.start < end and event.end > start]
    if overlapping:
        overlapping.sort(key=lambda item: (min(item.end, end) - max(item.start, start), item.event_id), reverse=True)
        return overlapping[:4], "overlap"
    if not events:
        return [], "transcript_anchor"
    nearest = sorted(
        events,
        key=lambda item: (
            max(0.0, item.start - end, start - item.end),
            item.event_id,
        ),
    )[:1]
    return nearest, "nearest"


def _event_facts(events: Sequence[Any], diagnostics: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    summaries: list[dict[str, Any]] = []
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in events:
        event_refs, rejected = candidate_discovery._evidence_refs(event, diagnostics)
        summaries.append(candidate_discovery._event_summary(event, event_refs, rejected))
        for ref in event_refs:
            if ref["record_id"] in seen:
                continue
            seen.add(ref["record_id"])
            refs.append(ref)
    refs.sort(key=lambda item: (item["record_id"], item["evidence_type"]))
    return summaries, refs


def _transcript_facts(
    words: Sequence[Mapping[str, Any]],
    beat: Beat,
    start: float,
    end: float,
    snapped: bool,
) -> dict[str, Any]:
    visible = [word for word in words if word["end"] > start and word["start"] < end]
    text = " ".join(str(item.get("text", "")).strip() for item in visible if str(item.get("text", "")).strip())
    word_seconds = sum(min(float(item["end"]), end) - max(float(item["start"]), start) for item in visible)
    coverage = _clamp(word_seconds / max(0.001, end - start))
    return {
        "origin": "local timed transcript",
        "word_count": len(visible),
        "text": text[:600],
        "tags": list(beat.tags),
        "terms": list(beat.terms),
        "strength": beat.strength,
        "beat_start": beat.start,
        "beat_end": beat.end,
        "beat_position": _round((beat.start - start) / max(0.001, end - start)),
        "word_coverage": _round(coverage),
        "natural_boundary": bool(snapped),
    }


def _make_beat_candidate(
    *,
    beat: Beat,
    start: float,
    end: float,
    snapped: bool,
    events: Sequence[Any],
    link_kind: str,
    event_summaries: Sequence[Mapping[str, Any]],
    refs: Sequence[Mapping[str, Any]],
    words: Sequence[Mapping[str, Any]],
    discovery_config: Any,
    identity: Mapping[str, Any],
    diagnostics: list[str],
    source_duration: float,
) -> ClipCandidate | None:
    if end - start <= 0 or end - start > discovery_config.max_candidate_seconds + 1e-6:
        return None
    anchor = "beat-" + canonical_hash(
        {
            "strategy": STRATEGY,
            "start": start,
            "end": end,
            "terms": list(beat.terms),
        }
    )
    event_ids = sorted({str(event.event_id) for event in events}) or [anchor]
    positive = sum(1 for item in refs if item.get("positive"))
    level = "weak"
    if positive:
        level = "multi_signal" if len({item.get("evidence_type") for item in refs}) > 1 else "single_signal"
    chunk_ids = sorted({str(item.get("chunk_id", "")) for item in refs if item.get("chunk_id")})
    transcript = _transcript_facts(words, beat, start, end, snapped)
    parameters = dict(discovery_config.to_dict())
    parameters.update(
        {
            "strategy": STRATEGY,
            "beat_index": beat.index,
            "beat_tags": list(beat.tags),
            "source_duration": _round(source_duration),
        }
    )
    discovery = {
        "method": DISCOVERY_METHOD,
        "basis": BEAT_BASIS,
        "reason": "transcript cue arc with observed setup, reaction and payoff context",
        "event_link": link_kind,
        "cue_terms": list(beat.terms),
        "cue_tags": list(beat.tags),
        "beat_start": beat.start,
        "beat_end": beat.end,
        "combined_event_ids": list(event_ids),
        "context_before": {"start": start, "end": beat.start, "basis": "timed transcript"},
        "context_after": {"start": beat.end, "end": end, "basis": "timed transcript"},
    }
    relationships = {
        "basis": "transcript_beat_context",
        "event_ids": event_ids,
        "sequence_positions": {str(event.event_id): index for index, event in enumerate(events)},
        "chunk_ids": chunk_ids,
        "cross_chunk": len(chunk_ids) > 1,
        "adjacent_events": [],
    }
    status = CandidateStatus.DISCOVERED.value
    if link_kind == "transcript_anchor" or not positive:
        status = CandidateStatus.UNCERTAIN.value
    candidate = ClipCandidate(
        source_identity=dict(identity),
        method=DISCOVERY_METHOD,
        status=status,
        start=_round(start),
        end=_round(end),
        duration=_round(end - start),
        event_ids=event_ids,
        evidence_refs=[dict(item) for item in refs],
        relationships=relationships,
        discovery=discovery,
        support={
            "events": [dict(item) for item in event_summaries],
            "transcript": transcript,
            "positive_evidence_count": positive,
            "non_positive_evidence_count": len(refs) - positive,
        },
        certainty={
            "level": level,
            "signals": sorted({str(item.get("evidence_type")) for item in refs}),
            "reasons": ["transcript beat plus bounded nearby Stage evidence"],
            "meaning": "local evidence availability; not semantic confidence",
        },
        validation={"status": "valid", "checks": ["interval", "duration", "event_ids", "evidence_refs"]},
        parameters=parameters,
    )
    try:
        return candidate.validate()
    except (TypeError, ValueError) as exc:
        diagnostics.append(f"discarded transcript beat candidate: {str(exc)[:300]}")
        return None


def _strategy_components(candidate: ClipCandidate) -> dict[str, dict[str, Any]]:
    support = candidate.support if isinstance(candidate.support, Mapping) else {}
    transcript = support.get("transcript") if isinstance(support.get("transcript"), Mapping) else {}
    tags = [str(item) for item in transcript.get("tags", []) if isinstance(item, str)]
    terms = [str(item) for item in transcript.get("terms", []) if isinstance(item, str)]
    strength = _finite(transcript.get("strength", 0.0), "transcript.strength")

    event_summaries = [item for item in support.get("events", []) if isinstance(item, Mapping)]
    signal_strengths: dict[str, float] = {}
    audio_signals: set[str] = set()
    visual_signals: set[str] = set()
    structure_statuses: list[str] = []
    coverage_values: list[float] = []
    for summary in event_summaries:
        signals = [str(item) for item in summary.get("signals", []) if isinstance(item, str)]
        audio_signals.update(signal for signal in signals if signal in AUDIO_SIGNALS)
        visual_signals.update(signal for signal in signals if signal in VISUAL_SIGNALS)
        raw = summary.get("max_strengths")
        if isinstance(raw, Mapping):
            for signal, value in raw.items():
                if signal in signal_strengths:
                    signal_strengths[str(signal)] = max(signal_strengths[str(signal)], _finite(value, "strength"))
                else:
                    signal_strengths[str(signal)] = _finite(value, "strength")
        structure = summary.get("structure")
        if isinstance(structure, Mapping):
            structure_statuses.extend(str(structure.get(name, "unavailable")) for name in ("buildup", "core", "aftermath"))
        coverage = summary.get("coverage")
        if isinstance(coverage, Mapping):
            coverage_values.append(1.0 if str(coverage.get("status")) == "verified" else 0.25)

    audio_strength = max((signal_strengths.get(signal, 0.0) for signal in audio_signals), default=0.0)
    visual_strength = max((signal_strengths.get(signal, 0.0) for signal in visual_signals), default=0.0)
    audio_signal_value = _clamp(0.45 + min(0.55, audio_strength / 0.5)) if audio_signals else 0.0
    visual_signal_value = _clamp(0.45 + min(0.55, visual_strength / 30.0)) if visual_signals else 0.0
    setup_present = bool(set(tags) & set(HOOK_CUES))
    payoff_present = bool(set(tags) & set(PAYOFF_CUES))
    position = _finite(transcript.get("beat_position", 1.0), "transcript.beat_position")
    support_count = min(3, len(coverage_values))
    completeness = _clamp(
        0.55 * (structure_statuses.count("supported") / max(1, len(structure_statuses)))
        + 0.25 * (min(coverage_values) if coverage_values else 0.0)
        + 0.20 * (support_count / 3.0)
    )
    hook = _clamp((0.6 if setup_present else 0.0) + (0.4 if payoff_present and position <= 0.5 else 0.0))

    return {
        "transcript_beat": _component(
            strength if tags else 0.0,
            "observed transcript cues",
            terms,
            "bounded weight from cue words present in the local transcript",
        ),
        "setup_payoff": _component(
            1.0 if setup_present and payoff_present else (0.5 if setup_present or payoff_present else 0.0),
            "transcript cue combination",
            tags,
            "setup and payoff cues observed in the same bounded window",
        ),
        "reaction_audio": _component(
            audio_signal_value,
            "measured Stage audio observations",
            sorted(audio_signals),
            "measured audio observations near the transcript beat",
        ),
        "visual_reaction": _component(
            visual_signal_value,
            "measured Stage visual observations",
            sorted(visual_signals),
            "measured visual observations near the transcript beat",
        ),
        "context_completeness": _component(
            completeness,
            "Stage structure and coverage",
            sorted(set(structure_statuses)),
            "supported setup/core/payoff regions and verified coverage only",
        ),
        "hook_retention": _component(
            hook,
            "transcript position and cue type",
            tags,
            "observed opening cue or payoff position inside the bounded window",
        ),
        "natural_boundary": _component(
            1.0 if transcript.get("natural_boundary") else 0.0,
            "timed transcript boundary",
            [f"word_count={transcript.get('word_count', 0)}"],
            "window edge snapped to an observed transcript word boundary where possible",
        ),
        "timeline_coverage": _component(
            _finite(transcript.get("word_coverage", 0.0), "transcript.word_coverage"),
            "timed transcript coverage",
            [f"word_count={transcript.get('word_count', 0)}"],
            "fraction of the window covered by observed timed transcript words",
        ),
    }


def _strategy_score(components: Mapping[str, Mapping[str, Any]]) -> float:
    total = sum(STRATEGY_WEIGHTS.values())
    if total <= 0:
        return 0.0
    return _clamp(sum(STRATEGY_WEIGHTS[name] * float(item["value"]) for name, item in components.items()) / total)


def _apply_strategy(result: candidate_ranking.CandidateRankingResult) -> candidate_ranking.CandidateRankingResult:
    for candidate in result.candidates:
        components = _strategy_components(candidate)
        strategy_score = _strategy_score(components)
        existing_quality = candidate.quality if isinstance(candidate.quality, Mapping) else {}
        existing_ranking = candidate.ranking if isinstance(candidate.ranking, Mapping) else {}
        base_score = _finite(existing_ranking.get("score", existing_quality.get("score", 0.0)), "ranking.score")
        final = _clamp(base_score + STRATEGY_INFLUENCE * (strategy_score - 0.5))
        quality_components = dict(existing_quality.get("components") or {})
        quality_components.update(components)
        candidate.quality = {
            **dict(existing_quality),
            "method": RANKING_METHOD,
            "components": quality_components,
            "score": _round(final),
        }
        ranking_components = dict(existing_ranking.get("components") or {})
        ranking_components.update(components)
        candidate.ranking = {
            **dict(existing_ranking),
            "method": RANKING_METHOD,
            "score": _round(final),
            "components": ranking_components,
            "strategy_score": _round(strategy_score),
            "strategy": STRATEGY,
            "rationale": "global evidence ranking plus local transcript beat, context and reaction evidence",
        }
        if candidate.status == CandidateStatus.DISCOVERED.value:
            candidate.status = CandidateStatus.RANKED.value
    result.candidates.sort(key=lambda item: (-float(item.ranking["score"]), item.start, item.candidate_id))
    for index, candidate in enumerate(result.candidates, 1):
        candidate.ranking["rank"] = index
    result.parameters.update({"strategy": STRATEGY, "ranking_method": RANKING_METHOD})
    result.diagnostics = sorted(
        set(
            [
                *result.diagnostics,
                f"{STRATEGY}: transcript beat arcs ranked with existing local audio, visual and context evidence",
            ]
        )
    )
    return result


def discover_and_rank(
    events: Iterable[Any],
    *,
    records: Iterable[Any] = (),
    transcript_words: Iterable[Any] | None = None,
    discovery_config: Mapping[str, Any] | None = None,
    ranking_config: Mapping[str, Any] | None = None,
    source_identity: Mapping[str, Any] | None = None,
    source_duration: Any = None,
    length: float = 60.0,
    min_len: float | None = None,
    brief: str = "",
    includes: Sequence[str] = (),
    excludes: Sequence[str] = (),
    cancel: Callable[[], bool] | None = None,
) -> candidate_ranking.CandidateRankingResult:
    """Discover event windows and transcript beat arcs, then rank them globally."""
    diagnostics: list[str] = []
    usable_events = _coerce_events(events, diagnostics)
    identity = dict(source_identity or (usable_events[0].source_identity if usable_events else {}))
    if not identity:
        diagnostics.append("no source identity; transcript beat discovery could not start")
        result = candidate_ranking.CandidateRankingResult(
            diagnostics=diagnostics,
            parameters={"strategy": STRATEGY, "beat_count": 0},
        )
        return _apply_strategy(result)

    try:
        duration = _finite(source_duration, "source_duration") if source_duration is not None else 0.0
    except (TypeError, ValueError):
        duration = 0.0
    max_len = max(1.0, _finite(length, "length"))
    low = max(0.0, _finite(min_len, "min_len")) if min_len is not None else min(max_len, 5.0)

    baseline = candidate_discovery.discover_candidates(
        usable_events,
        config=discovery_config,
        source_identity=identity,
        cancel=cancel,
    )
    words = _coerce_words(transcript_words, duration)
    if duration <= 0:
        known_ends = [item.end for item in usable_events] + [item["end"] for item in words]
        duration = max(known_ends, default=0.0)
    beats = build_beats(words, source_duration=duration, length=max_len)
    drafted: list[ClipCandidate] = list(baseline.candidates)
    beat_windows: list[tuple[float, float]] = []
    record_list = list(records or ())

    for beat in beats:
        if cancel is not None and cancel():
            diagnostics.append("cancelled while drafting transcript beat arcs")
            break
        start, end, snapped = _bounded_window(
            beat,
            words,
            min_len=low,
            max_len=max_len,
            source_duration=duration,
        )
        if end <= start:
            continue
        linked, link_kind = _linked_events(usable_events, start, end)
        event_summaries, event_refs = _event_facts(linked, diagnostics)
        refs = _record_refs(record_list, start, end)
        if not refs:
            refs = event_refs
        candidate = _make_beat_candidate(
            beat=beat,
            start=start,
            end=end,
            snapped=snapped,
            events=linked,
            link_kind=link_kind,
            event_summaries=event_summaries,
            refs=refs,
            words=words,
            discovery_config=candidate_discovery.DiscoveryConfig.from_mapping(discovery_config),
            identity=identity,
            diagnostics=diagnostics,
            source_duration=duration,
        )
        if candidate is not None:
            drafted.append(candidate)
            beat_windows.append((start, end))

    result = candidate_ranking.build_ranking(drafted, config=ranking_config, cancel=cancel)
    result.diagnostics = [*baseline.diagnostics, *diagnostics, *result.diagnostics]
    merged: list[tuple[float, float]] = sorted(beat_windows)
    covered = 0.0
    for start, end in merged:
        if covered and start <= covered:
            covered = max(covered, end)
        else:
            covered += end - start
    result.parameters.update(
        {
            "strategy": STRATEGY,
            "discovery_method": DISCOVERY_METHOD,
            "beat_count": len(beats),
            "beat_candidates": len(beat_windows),
            "beat_coverage_seconds": _round(covered),
            "source_duration": _round(duration),
            "brief_terms": sorted({_token(item) for item in re.findall(r"\w+", brief.casefold()) if _token(item)}),
            "include_terms": sorted({_token(item) for item in includes}),
            "exclude_terms": sorted({_token(item) for item in excludes}),
        }
    )
    result.diagnostics.append(
        f"{STRATEGY}: {len(beats)} transcript beats produced {len(beat_windows)} bounded arc candidates"
    )
    return _apply_strategy(result)
