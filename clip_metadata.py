"""Deterministic, evidence-grounded metadata for refined clip candidates.

This Stage 7 library describes only the supplied refined clip interval. It uses
Stage 2-6 records and word-timed transcripts that the caller has already made
available; it performs no model inference, network access or semantic claim.
"""
from __future__ import annotations

import copy
import os
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from boundary_refinement import (
    REFINEMENT_METHOD,
    RefinedCandidate,
    RefinementResult,
)
from curation import extract_hook, hook_supported
from event_continuity import AUDIO_EVENT_SIGNALS, VISUAL_EVENT_SIGNALS
from evidence import EvidenceRecord
from timeline import finite_decimal
from timeline_checkpoint import CheckpointError, canonical_hash

METADATA_SCHEMA_VERSION = 1
METADATA_METHOD = "evidence-grounded-metadata-v1"

VALID_CONFIDENCE_LEVELS = frozenset({"none", "low", "medium", "high"})
VALID_VALIDATION_STATUSES = frozenset({"valid", "uncertain", "incomplete", "invalid"})
VALID_HOOK_KINDS = frozenset({"unavailable", "generated_caption", "transcript_extract"})
POSITIVE_RECORD_STATUSES = frozenset({"ok", "degraded"})

TIME_TOLERANCE = 1e-6
SIGNAL_ORDER = (
    "audio_peak",
    "audio_level_change",
    "audio_activity",
    "visual_scene_change",
    "visual_activity",
    "audio",
    "visual",
    "transcript",
    "buildup",
    "core",
    "aftermath",
)
SIGNAL_LABELS = {
    "audio_peak": "an audio peak",
    "audio_level_change": "an audio level change",
    "audio_activity": "audio activity",
    "visual_scene_change": "a visual scene change",
    "visual_activity": "visual activity",
    "audio": "analyzed audio evidence",
    "visual": "analyzed visual evidence",
    "transcript": "word-timed transcript words",
    "buildup": "supported buildup",
    "core": "supported core activity",
    "aftermath": "supported aftermath",
}
SIGNAL_TAGS = {
    "audio_peak": "audio-peak",
    "audio_level_change": "audio-level-change",
    "audio_activity": "audio-activity",
    "visual_scene_change": "visual-scene-change",
    "visual_activity": "visual-activity",
    "audio": "audio-evidence",
    "visual": "visual-evidence",
    "transcript": "transcript",
    "buildup": "buildup",
    "core": "clip-core",
    "aftermath": "aftermath",
}
KNOWN_SIGNALS = frozenset(SIGNAL_ORDER)


def _finite_float(value: Any, name: str) -> float:
    return float(finite_decimal(value, name))


def _round_time(value: float) -> float:
    return round(_finite_float(value, "time"), 6)


def _intervals_from(values: Any) -> list[tuple[float, float]]:
    if not isinstance(values, (list, tuple)):
        return []
    result: list[tuple[float, float]] = []
    for item in values:
        if not isinstance(item, Mapping):
            continue
        try:
            start = _finite_float(item.get("start"), "interval.start")
            end = _finite_float(item.get("end"), "interval.end")
        except (TypeError, ValueError):
            continue
        if end > start:
            result.append((start, end))
    return sorted(result)


def _merge_intervals(values: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(values):
        if merged and start <= merged[-1][1] + TIME_TOLERANCE:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _subtract_interval(
    segment: tuple[float, float],
    covered: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    remaining = [segment]
    for cover_start, cover_end in covered:
        next_remaining: list[tuple[float, float]] = []
        for start, end in remaining:
            if cover_end <= start + TIME_TOLERANCE or cover_start >= end - TIME_TOLERANCE:
                next_remaining.append((start, end))
                continue
            if start < cover_start - TIME_TOLERANCE:
                next_remaining.append((start, min(end, cover_start)))
            if end > cover_end + TIME_TOLERANCE:
                next_remaining.append((max(start, cover_end), end))
        remaining = next_remaining
    return remaining


def _intersects(first: tuple[float, float], second: tuple[float, float]) -> bool:
    return first[0] < second[1] - TIME_TOLERANCE and second[0] < first[1] - TIME_TOLERANCE


def _overlap(
    first_start: float,
    first_end: float,
    second_start: float,
    second_end: float,
) -> tuple[float, float] | None:
    start = max(first_start, second_start)
    end = min(first_end, second_end)
    if end <= start + TIME_TOLERANCE:
        return None
    return (start, end)


def _segment_covered(
    segment: tuple[float, float] | None,
    verified: Sequence[tuple[float, float]],
    gaps: Sequence[tuple[float, float]],
) -> bool:
    if segment is None:
        return False
    for gap in gaps:
        if _intersects(segment, gap):
            return False
    return not _subtract_interval(segment, _merge_intervals(verified))


def _source_hash(source: Mapping[str, Any]) -> str:
    return canonical_hash(dict(source))


def _source_tokens(source: Mapping[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for key in ("source_id", "id", "name", "filename", "path", "key"):
        value = source.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        text = value.strip()
        tokens.add(text)
        base = os.path.basename(text)
        tokens.add(base)
        tokens.add(os.path.splitext(base)[0])
    return {item for item in tokens if item}


def _normalise_tag(value: Any) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value).casefold()).strip("-")
    return text


def _string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"{name} must be a list of strings")
    return list(value)


def _serializable(value: Any, name: str) -> None:
    try:
        canonical_hash(value)
    except CheckpointError as exc:
        raise ValueError(f"{name} is not serializable: {exc}") from exc


@dataclass
class MetadataConfig:
    """Bounded, transparent parameters for deterministic text generation."""

    title_excerpt_words: int = 7
    description_excerpt_words: int = 12
    max_excerpt_words: int = 12
    max_hook_words: int = 12
    max_tags: int = 6
    max_hashtags: int = 5
    min_transcript_words_for_hook: int = 4
    include_time_range: bool = True

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> MetadataConfig:
        values = dict(data or {})

        def integer(name: str, default: int) -> int:
            value = values.get(name, default)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            return value

        def boolean(name: str, default: bool) -> bool:
            value = values.get(name, default)
            if not isinstance(value, bool):
                raise TypeError(f"{name} must be a boolean")
            return value

        config = cls(
            title_excerpt_words=integer("title_excerpt_words", cls.title_excerpt_words),
            description_excerpt_words=integer(
                "description_excerpt_words", cls.description_excerpt_words
            ),
            max_excerpt_words=integer("max_excerpt_words", cls.max_excerpt_words),
            max_hook_words=integer("max_hook_words", cls.max_hook_words),
            max_tags=integer("max_tags", cls.max_tags),
            max_hashtags=integer("max_hashtags", cls.max_hashtags),
            min_transcript_words_for_hook=integer(
                "min_transcript_words_for_hook", cls.min_transcript_words_for_hook
            ),
            include_time_range=boolean("include_time_range", cls.include_time_range),
        )
        return config.validated()

    def validated(self) -> MetadataConfig:
        fields = (
            "title_excerpt_words",
            "description_excerpt_words",
            "max_excerpt_words",
            "max_hook_words",
            "max_tags",
            "max_hashtags",
            "min_transcript_words_for_hook",
        )
        for name in fields:
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value < 0:
                raise ValueError(f"{name} cannot be negative")
        if self.max_tags > 12 or self.max_hashtags > 12:
            raise ValueError("tag limits cannot exceed twelve")
        if not isinstance(self.include_time_range, bool):
            raise TypeError("include_time_range must be a boolean")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "title_excerpt_words": self.title_excerpt_words,
            "description_excerpt_words": self.description_excerpt_words,
            "max_excerpt_words": self.max_excerpt_words,
            "max_hook_words": self.max_hook_words,
            "max_tags": self.max_tags,
            "max_hashtags": self.max_hashtags,
            "min_transcript_words_for_hook": self.min_transcript_words_for_hook,
            "include_time_range": self.include_time_range,
        }


@dataclass
class ClipMetadata:
    """A separate, serializable metadata record for one refined candidate."""

    schema_version: int = METADATA_SCHEMA_VERSION
    metadata_id: str = ""
    method: str = METADATA_METHOD
    candidate_id: str = ""
    refinement_id: str = ""
    source_identity: dict[str, Any] = field(default_factory=dict)
    start: float = 0.0
    end: float = 0.0
    duration: float = 0.0
    title: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    hashtags: list[str] = field(default_factory=list)
    hook_kind: str = "unavailable"
    hook_text: str = ""
    hook_is_spoken_quote: bool = False
    hook_basis: list[str] = field(default_factory=list)
    transcript_excerpt: str = ""
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    rationale: list[str] = field(default_factory=list)
    confidence: dict[str, Any] = field(default_factory=dict)
    uncertainty: dict[str, Any] = field(default_factory=dict)
    validation: dict[str, Any] = field(default_factory=dict)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)

    def identity_payload(self) -> dict[str, Any]:
        """Stable inputs only; generated prose and display references are excluded."""
        return {
            "schema_version": self.schema_version,
            "method": self.method,
            "candidate_id": self.candidate_id,
            "refinement_id": self.refinement_id,
            "source_hash": _source_hash(self.source_identity),
            "start": _round_time(self.start),
            "end": _round_time(self.end),
            "parameters_hash": canonical_hash(self.parameters),
            "evidence_hashes": sorted(canonical_hash(item) for item in self.evidence_refs),
        }

    def compute_id(self) -> str:
        return canonical_hash(self.identity_payload())

    def validate(self) -> ClipMetadata:
        if self.schema_version != METADATA_SCHEMA_VERSION or isinstance(self.schema_version, bool):
            raise ValueError("unsupported metadata schema version")
        if not isinstance(self.method, str) or not self.method:
            raise ValueError("method must be a non-empty string")
        if not isinstance(self.candidate_id, str) or not self.candidate_id:
            raise ValueError("candidate_id is required")
        if not isinstance(self.refinement_id, str) or not self.refinement_id:
            raise ValueError("refinement_id is required")
        if not isinstance(self.source_identity, dict) or not self.source_identity:
            raise ValueError("source_identity must be a non-empty object")
        start = _finite_float(self.start, "metadata.start")
        end = _finite_float(self.end, "metadata.end")
        if not (0 <= start < end):
            raise ValueError("metadata interval is invalid")
        if abs(_finite_float(self.duration, "metadata.duration") - (end - start)) > TIME_TOLERANCE:
            raise ValueError("metadata duration does not match the interval")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("title is required")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ValueError("description is required")
        if self.hook_kind not in VALID_HOOK_KINDS:
            raise ValueError("invalid hook kind")
        if not isinstance(self.hook_is_spoken_quote, bool):
            raise TypeError("hook_is_spoken_quote must be a boolean")
        if self.hook_kind == "unavailable" and self.hook_text:
            raise ValueError("unavailable hook cannot carry text")
        if self.hook_kind == "transcript_extract" and not self.hook_is_spoken_quote:
            raise ValueError("transcript extracts must be marked as spoken-quote sourced")
        if self.hook_kind == "generated_caption" and self.hook_is_spoken_quote:
            raise ValueError("generated captions cannot be marked as spoken quotes")
        for name in ("tags", "hashtags", "hook_basis", "rationale", "diagnostics"):
            _string_list(getattr(self, name), name)
        if len(set(self.tags)) != len(self.tags):
            raise ValueError("tags cannot contain duplicates")
        if any(not tag or tag != _normalise_tag(tag) for tag in self.tags):
            raise ValueError("tags must be non-empty and normalized")
        if len(set(self.hashtags)) != len(self.hashtags):
            raise ValueError("hashtags cannot contain duplicates")
        if any(
            not item.startswith("#") or not item[1:] or item[1:] != _normalise_tag(item[1:])
            for item in self.hashtags
        ):
            raise ValueError("hashtags must be normalized tags prefixed with #")
        if not isinstance(self.transcript_excerpt, str):
            raise TypeError("transcript_excerpt must be a string")
        if not isinstance(self.evidence_refs, list) or any(
            not isinstance(item, dict) for item in self.evidence_refs
        ):
            raise ValueError("evidence_refs must be a list of objects")
        for name in ("confidence", "uncertainty", "validation", "parameters"):
            if not isinstance(getattr(self, name), dict):
                raise TypeError(f"{name} must be an object")
        if self.confidence.get("level") not in VALID_CONFIDENCE_LEVELS:
            raise ValueError("invalid confidence level")
        if self.validation.get("status") not in VALID_VALIDATION_STATUSES:
            raise ValueError("invalid validation status")
        for name, value in (
            ("source_identity", self.source_identity),
            ("evidence_refs", self.evidence_refs),
            ("confidence", self.confidence),
            ("uncertainty", self.uncertainty),
            ("validation", self.validation),
            ("diagnostics", self.diagnostics),
            ("parameters", self.parameters),
        ):
            _serializable(value, name)
        expected_id = self.compute_id()
        if not self.metadata_id:
            self.metadata_id = expected_id
        elif self.metadata_id != expected_id:
            raise ValueError("metadata_id does not match metadata identity")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "metadata_id": self.metadata_id,
            "method": self.method,
            "candidate_id": self.candidate_id,
            "refinement_id": self.refinement_id,
            "source_identity": dict(self.source_identity),
            "start": self.start,
            "end": self.end,
            "duration": self.duration,
            "title": self.title,
            "description": self.description,
            "tags": list(self.tags),
            "hashtags": list(self.hashtags),
            "hook_kind": self.hook_kind,
            "hook_text": self.hook_text,
            "hook_is_spoken_quote": self.hook_is_spoken_quote,
            "hook_basis": list(self.hook_basis),
            "transcript_excerpt": self.transcript_excerpt,
            "evidence_refs": [copy.deepcopy(dict(item)) for item in self.evidence_refs],
            "rationale": list(self.rationale),
            "confidence": copy.deepcopy(self.confidence),
            "uncertainty": copy.deepcopy(self.uncertainty),
            "validation": copy.deepcopy(self.validation),
            "diagnostics": list(self.diagnostics),
            "parameters": copy.deepcopy(self.parameters),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClipMetadata:
        try:
            record = cls(
                schema_version=int(data["schema_version"]),
                metadata_id=str(data.get("metadata_id", "")),
                method=str(data["method"]),
                candidate_id=str(data["candidate_id"]),
                refinement_id=str(data["refinement_id"]),
                source_identity=dict(data["source_identity"]),
                start=float(data["start"]),
                end=float(data["end"]),
                duration=float(data["duration"]),
                title=str(data["title"]),
                description=str(data["description"]),
                tags=[str(item) for item in data["tags"]],
                hashtags=[str(item) for item in data["hashtags"]],
                hook_kind=str(data["hook_kind"]),
                hook_text=str(data.get("hook_text", "")),
                hook_is_spoken_quote=bool(data["hook_is_spoken_quote"]),
                hook_basis=[str(item) for item in data.get("hook_basis", [])],
                transcript_excerpt=str(data.get("transcript_excerpt", "")),
                evidence_refs=[dict(item) for item in data.get("evidence_refs", [])],
                rationale=[str(item) for item in data.get("rationale", [])],
                confidence=dict(data["confidence"]),
                uncertainty=dict(data["uncertainty"]),
                validation=dict(data["validation"]),
                diagnostics=[str(item) for item in data.get("diagnostics", [])],
                parameters=dict(data.get("parameters", {})),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid metadata record: {exc}") from exc
        return record.validate()


@dataclass
class MetadataResult:
    """Deterministic Stage 7 outcome retaining every evaluated refinement."""

    candidates: list[ClipMetadata] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
    parameters: dict[str, Any] = field(default_factory=dict)
    evaluated_count: int = 0
    generated_count: int = 0
    fallback_count: int = 0
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": METADATA_METHOD,
            "candidates": [item.to_dict() for item in self.candidates],
            "diagnostics": sorted(self.diagnostics),
            "parameters": dict(self.parameters),
            "evaluated_count": self.evaluated_count,
            "generated_count": self.generated_count,
            "fallback_count": self.fallback_count,
            "cancelled": self.cancelled,
        }


@dataclass(frozen=True)
class _Transcript:
    words: tuple[dict[str, Any], ...]
    source_identity: dict[str, Any]
    source_id: str
    origin: str
    language: str


@dataclass(frozen=True)
class _WordIndex:
    starts: tuple[float, ...]
    max_ends: tuple[float, ...]


@dataclass(frozen=True)
class _RecordIndex:
    records: tuple[Any, ...]
    starts: tuple[float, ...]
    max_ends: tuple[float, ...]


@dataclass(frozen=True)
class _MetadataIndex:
    transcripts: tuple[_Transcript, ...]
    events_by_id: dict[str, Any]
    event_lists_by_id: dict[str, tuple[Any, ...]]
    records_by_source: dict[str, _RecordIndex]
    nonpositive_by_source: dict[str, tuple[Any, ...]]
    source_hashes: dict[int, str]
    word_indexes: dict[int, _WordIndex]

    @classmethod
    def build(
        cls,
        events: Sequence[Any],
        records: Sequence[Any],
        transcripts: Sequence[_Transcript],
    ) -> _MetadataIndex:
        """Build per-call indexes; no state survives between generator calls."""
        events_by_id: dict[str, Any] = {}
        event_lists: dict[str, list[Any]] = {}
        for event in events:
            event_id = str(event.event_id)
            events_by_id[event_id] = event
            event_lists.setdefault(event_id, []).append(event)

        source_hashes: dict[int, str] = {}
        raw_by_source: dict[str, list[Any]] = {}
        nonpositive: dict[str, list[Any]] = {}
        for record in records:
            source_hash = _cached_source_hash(record.source_identity, source_hashes)
            if str(record.status) not in POSITIVE_RECORD_STATUSES:
                nonpositive.setdefault(source_hash, []).append(record)
                continue
            raw_by_source.setdefault(source_hash, []).append(record)

        records_by_source: dict[str, _RecordIndex] = {}
        for source_hash, items in raw_by_source.items():
            starts = tuple(float(item.start) for item in items)
            running_end = float("-inf")
            max_ends: list[float] = []
            for item in items:
                running_end = max(running_end, float(item.end))
                max_ends.append(running_end)
            records_by_source[source_hash] = _RecordIndex(tuple(items), starts, tuple(max_ends))

        word_indexes: dict[int, _WordIndex] = {}
        for transcript in transcripts:
            _cached_source_hash(transcript.source_identity, source_hashes)
            starts = tuple(float(word["start"]) for word in transcript.words)
            running_end = float("-inf")
            max_ends = []
            for word in transcript.words:
                running_end = max(running_end, float(word["end"]))
                max_ends.append(running_end)
            word_indexes[id(transcript)] = _WordIndex(starts, tuple(max_ends))

        return cls(
            transcripts=tuple(transcripts),
            events_by_id=events_by_id,
            event_lists_by_id={key: tuple(value) for key, value in event_lists.items()},
            records_by_source=records_by_source,
            nonpositive_by_source={key: tuple(value) for key, value in nonpositive.items()},
            source_hashes=source_hashes,
            word_indexes=word_indexes,
        )


def _cached_source_hash(source: Mapping[str, Any], cache: dict[int, str]) -> str:
    key = id(source)
    value = cache.get(key)
    if value is None:
        value = _source_hash(source)
        cache[key] = value
    return value


def _record_indices(entry: _RecordIndex | None, refined: RefinedCandidate) -> list[int]:
    """Return source-matching record positions overlapping the refined interval."""
    if entry is None:
        return []
    end_limit = refined.end - TIME_TOLERANCE
    start_limit = refined.start + TIME_TOLERANCE
    position = bisect_left(entry.starts, end_limit) - 1
    indices: list[int] = []
    while position >= 0 and entry.max_ends[position] > start_limit:
        record = entry.records[position]
        if record.start < end_limit and record.end > start_limit:
            indices.append(position)
        position -= 1
    indices.reverse()
    return indices


def _coerce_refinements(values: Any, diagnostics: list[str]) -> list[RefinedCandidate]:
    if values is None:
        return []
    if isinstance(values, (RefinedCandidate, RefinementResult, Mapping)):
        source: Iterable[Any] = [values]
    elif isinstance(values, (list, tuple)):
        source = values
    else:
        raise TypeError("refinements must be refined candidates, a refinement result, or a sequence")
    result: list[RefinedCandidate] = []
    for item in source:
        if isinstance(item, RefinedCandidate):
            result.append(copy.deepcopy(item).validate())
            continue
        if isinstance(item, RefinementResult):
            for record in item.candidates:
                result.append(copy.deepcopy(record).validate())
            continue
        if isinstance(item, Mapping):
            try:
                if item.get("method") == REFINEMENT_METHOD and "candidates" in item:
                    for document in item["candidates"]:
                        result.append(RefinedCandidate.from_dict(document))
                else:
                    result.append(RefinedCandidate.from_dict(item))
            except (KeyError, TypeError, ValueError) as exc:
                diagnostics.append(f"ignored invalid refinement record: {exc}")
            continue
        diagnostics.append("ignored invalid refinement record")
    return result


def _coerce_events(values: Iterable[Any], diagnostics: list[str]) -> list[Any]:
    result: list[Any] = []
    for item in values or ():
        if hasattr(item, "validate") and hasattr(item, "event_id"):
            result.append(copy.deepcopy(item).validate())
            continue
        if isinstance(item, Mapping):
            try:
                from context_events import ContextEvent

                result.append(ContextEvent.from_dict(item))
            except (KeyError, TypeError, ValueError) as exc:
                diagnostics.append(f"ignored invalid event: {exc}")
            continue
        diagnostics.append("ignored invalid event")
    return result


def _coerce_records(values: Iterable[Any], diagnostics: list[str]) -> list[Any]:
    result: list[Any] = []
    for item in values or ():
        if hasattr(item, "validate") and hasattr(item, "record_id"):
            result.append(copy.deepcopy(item).validate())
            continue
        if isinstance(item, Mapping):
            try:
                result.append(EvidenceRecord.from_dict(item))
            except (KeyError, TypeError, ValueError) as exc:
                diagnostics.append(f"ignored invalid evidence record: {exc}")
            continue
        diagnostics.append("ignored invalid evidence record")
    return result


def _coerce_transcripts(values: Iterable[Any], diagnostics: list[str]) -> list[_Transcript]:
    result: list[_Transcript] = []
    for item in values or ():
        data: Mapping[str, Any] | list[Any]
        if isinstance(item, _Transcript):
            result.append(item)
            continue
        if isinstance(item, Mapping):
            data = item
            raw_words = item.get("words")
        elif isinstance(item, (list, tuple)):
            data = {}
            raw_words = item
        else:
            diagnostics.append("ignored invalid transcript")
            continue
        if not isinstance(raw_words, (list, tuple)):
            diagnostics.append("ignored transcript without a word list")
            continue
        words: list[dict[str, Any]] = []
        for word in raw_words:
            if not isinstance(word, Mapping):
                diagnostics.append("ignored invalid transcript word")
                continue
            try:
                start = _finite_float(word.get("start"), "transcript.start")
                end = _finite_float(word.get("end"), "transcript.end")
            except (TypeError, ValueError):
                diagnostics.append("ignored transcript word with invalid timestamps")
                continue
            text = str(word.get("text", "")).strip()
            if end <= start or not text:
                diagnostics.append("ignored transcript word with empty text or interval")
                continue
            words.append({"start": _round_time(start), "end": _round_time(end), "text": text})
        if not words:
            diagnostics.append("ignored transcript with no usable words")
            continue
        source_identity = data.get("source_identity") if isinstance(data, Mapping) else None
        source = dict(source_identity) if isinstance(source_identity, Mapping) else {}
        result.append(
            _Transcript(
                words=tuple(sorted(words, key=lambda word: (word["start"], word["end"], word["text"]))),
                source_identity=source,
                source_id=str(data.get("source_id", "")) if isinstance(data, Mapping) else "",
                origin=str(data.get("origin", "")) if isinstance(data, Mapping) else "",
                language=str(data.get("language", "")) if isinstance(data, Mapping) else "",
            )
        )
    return result


def _transcript_source_match(
    refined: RefinedCandidate,
    transcript: _Transcript,
    diagnostics: list[str],
    prefix: str,
) -> bool:
    candidate_source = refined.source_identity
    if transcript.source_identity:
        if _source_hash(transcript.source_identity) == _source_hash(candidate_source):
            return True
        diagnostics.append(f"{prefix}: ignored transcript with a different source identity")
        return False
    if transcript.source_id:
        if transcript.source_id in _source_tokens(candidate_source):
            return True
        diagnostics.append(f"{prefix}: ignored transcript whose source_id did not match the clip")
        return False
    diagnostics.append(f"{prefix}: ignored transcript without a declared source")
    return False


def _clip_words(
    refined: RefinedCandidate,
    transcript: _Transcript,
    diagnostics: list[str],
    prefix: str,
    word_index: _WordIndex | None = None,
) -> list[dict[str, Any]]:
    if not _transcript_source_match(refined, transcript, diagnostics, prefix):
        return []
    selected: list[dict[str, Any]] = []
    partial = 0
    if word_index is None:
        for word in transcript.words:
            if (
                word["start"] >= refined.start - TIME_TOLERANCE
                and word["end"] <= refined.end + TIME_TOLERANCE
            ):
                selected.append(word)
            elif word["end"] > refined.start and word["start"] < refined.end:
                partial += 1
    else:
        lower = refined.start - TIME_TOLERANCE
        upper = refined.end + TIME_TOLERANCE
        first = bisect_left(word_index.starts, lower)
        last = bisect_left(word_index.starts, upper)
        for position in range(first, last):
            word = transcript.words[position]
            if word["end"] <= upper:
                selected.append(word)
            elif word["end"] > refined.start and word["start"] < refined.end:
                partial += 1
        position = first - 1
        while position >= 0 and word_index.max_ends[position] > refined.start:
            word = transcript.words[position]
            if word["end"] > refined.start and word["start"] < refined.end:
                partial += 1
            position -= 1
    if partial:
        diagnostics.append(
            f"{prefix}: excluded {partial} transcript word(s) crossing refined clip boundaries"
        )
    return sorted(selected, key=lambda word: (word["start"], word["end"], word["text"]))


def _coverage_parts(refined: RefinedCandidate) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    coverage = refined.coverage if isinstance(refined.coverage, Mapping) else {}
    return _intervals_from(coverage.get("verified_intervals")), _intervals_from(coverage.get("gaps"))


def _ref_key(ref: Mapping[str, Any]) -> tuple[str, str, str, str, float, float]:
    return (
        str(ref.get("type", "")),
        str(ref.get("record_id", "")),
        str(ref.get("event_id", "")),
        str(ref.get("observation_id", "")),
        _round_time(ref.get("start", 0.0)),
        _round_time(ref.get("end", 0.0)),
    )


def _add_ref(
    refs: list[dict[str, Any]],
    ref: dict[str, Any],
    seen: set[tuple[str, str, str, str, float, float]] | None = None,
) -> None:
    key = _ref_key(ref)
    if seen is not None and key in seen:
        return
    for item in refs:
        if _ref_key(item) == key:
            if seen is not None:
                seen.add(key)
            return
    refs.append(ref)
    if seen is not None:
        seen.add(key)


def _event_coverage_ok(event: Any, refined: RefinedCandidate) -> bool:
    coverage = event.coverage if isinstance(event.coverage, Mapping) else {}
    if str(coverage.get("status", "unknown")) != "verified":
        return False
    verified, gaps = _coverage_parts(refined)
    event_gaps = _intervals_from(coverage.get("gaps"))
    segment = _overlap(event.start, event.end, refined.start, refined.end)
    return _segment_covered(segment, verified, gaps + event_gaps)


def _relevant_events(
    refined: RefinedCandidate,
    index: _MetadataIndex,
    diagnostics: list[str],
    prefix: str,
) -> list[dict[str, Any]]:
    candidate_ids = set(refined.provenance.get("candidate_event_ids", []))
    original = refined.original_candidate if isinstance(refined.original_candidate, Mapping) else {}
    candidate_ids.update(str(item) for item in original.get("event_ids", []))
    relevant: dict[str, dict[str, Any]] = {}
    for ref in refined.contextual_event_refs:
        if not isinstance(ref, Mapping):
            continue
        event_id = str(ref.get("event_id", ""))
        if not event_id or event_id not in candidate_ids:
            continue
        try:
            start = _finite_float(ref.get("start"), "event_ref.start")
            end = _finite_float(ref.get("end"), "event_ref.end")
        except (TypeError, ValueError):
            continue
        if str(ref.get("event_status", "constructed")) == "incomplete":
            continue
        if _overlap(start, end, refined.start, refined.end) is None:
            diagnostics.append(f"{prefix}: ignored event ref outside the refined clip interval")
            continue
        relevant[event_id] = {
            "event_id": event_id,
            "start": start,
            "end": end,
            "coverage_status": str(ref.get("coverage_status", "unknown")),
            "roles": sorted(str(item) for item in ref.get("roles", []) if isinstance(item, str)),
            "event": index.events_by_id.get(event_id),
        }
    for event_id in candidate_ids:
        for event in index.event_lists_by_id.get(event_id, ()):
            if event.event_id in relevant:
                continue
            if str(event.status) == "incomplete":
                continue
            if _overlap(event.start, event.end, refined.start, refined.end) is None:
                continue
            coverage = event.coverage if isinstance(event.coverage, Mapping) else {}
            relevant[event.event_id] = {
                "event_id": event.event_id,
                "start": event.start,
                "end": event.end,
                "coverage_status": str(coverage.get("status", "unknown")),
                "roles": ["candidate_event"],
                "event": event,
            }
    return sorted(relevant.values(), key=lambda item: (item["start"], item["end"], item["event_id"]))


def _event_evidence(
    refined: RefinedCandidate,
    index: _MetadataIndex,
    diagnostics: list[str],
    prefix: str,
) -> tuple[set[str], list[dict[str, Any]], list[str]]:
    signals: set[str] = set()
    refs: list[dict[str, Any]] = []
    uncertainty: list[str] = []
    seen: set[tuple[str, str, str, str, float, float]] = set()
    for item in _relevant_events(refined, index, diagnostics, prefix):
        event = item["event"]
        _add_ref(
            refs,
            {
                "type": "event",
                "event_id": item["event_id"],
                "start": _round_time(item["start"]),
                "end": _round_time(item["end"]),
                "event_status": str(event.status) if event is not None else "unknown",
                "coverage_status": item["coverage_status"],
                "roles": item["roles"],
            },
            seen,
        )
        if event is None:
            if item["coverage_status"] == "verified":
                for role in item["roles"]:
                    if role in {"buildup", "core", "aftermath"} and role in SIGNAL_TAGS:
                        signals.add(role)
            else:
                uncertainty.append("a referenced contextual event had unverified coverage")
            continue
        if str(event.status) != "constructed":
            uncertainty.append("a referenced contextual event was uncertain")
            continue
        if not _event_coverage_ok(event, refined):
            uncertainty.append("contextual event coverage was not verified for the refined interval")
            continue
        structure = event.structure if isinstance(event.structure, Mapping) else {}
        for name in ("buildup", "core", "aftermath"):
            region = structure.get(name)
            if not isinstance(region, Mapping):
                continue
            try:
                region_start = _finite_float(region.get("start"), "region.start")
                region_end = _finite_float(region.get("end"), "region.end")
            except (TypeError, ValueError):
                continue
            if _overlap(region_start, region_end, refined.start, refined.end) is None:
                continue
            status = str(region.get("status", "unavailable"))
            if status == "supported":
                signals.add(name)
            elif status == "uncertain":
                uncertainty.append(f"{name} evidence was marked uncertain")
        for observation in event.observations:
            if not isinstance(observation, Mapping):
                continue
            signal = str(observation.get("signal", ""))
            if signal not in KNOWN_SIGNALS:
                continue
            if str(observation.get("record_status", "")) not in POSITIVE_RECORD_STATUSES:
                continue
            try:
                obs_start = _finite_float(observation.get("start"), "observation.start")
                obs_end = _finite_float(observation.get("end"), "observation.end")
            except (TypeError, ValueError):
                continue
            if _overlap(obs_start, obs_end, refined.start, refined.end) is None:
                continue
            signals.add(signal)
            _add_ref(
                refs,
                {
                    "type": "observation",
                    "event_id": event.event_id,
                    "observation_id": str(observation.get("observation_id", "")),
                    "signal": signal,
                    "start": _round_time(obs_start),
                    "end": _round_time(obs_end),
                    "record_id": str(observation.get("record_id", "")),
                    "record_status": str(observation.get("record_status", "unknown")),
                },
                seen,
            )
    return signals, refs, uncertainty


def _record_evidence(
    refined: RefinedCandidate,
    index: _MetadataIndex,
    diagnostics: list[str],
    prefix: str,
) -> tuple[set[str], list[dict[str, Any]], list[str]]:
    signals: set[str] = set()
    refs: list[dict[str, Any]] = []
    uncertainty: list[str] = []
    seen: set[tuple[str, str, str, str, float, float]] = set()
    verified, gaps = _coverage_parts(refined)
    source_hash = _cached_source_hash(refined.source_identity, index.source_hashes)
    record_sources = set(index.records_by_source) | set(index.nonpositive_by_source)
    if any(key != source_hash for key in record_sources):
        diagnostics.append(f"{prefix}: ignored evidence record from a different source")
    for record in index.nonpositive_by_source.get(source_hash, ()):
        uncertainty.append(f"evidence record {record.record_id} was {record.status}, not positive")
    entry = index.records_by_source.get(source_hash)
    for position in _record_indices(entry, refined):
        record = entry.records[position]
        segment = _overlap(record.start, record.end, refined.start, refined.end)
        if segment is None:
            continue
        if not _segment_covered(segment, verified, gaps):
            uncertainty.append(f"evidence record {record.record_id} overlapped an uncovered interval")
            continue
        modality = str(record.evidence_type)
        signals.add(modality)
        _add_ref(
            refs,
            {
                "type": "record",
                "record_id": record.record_id,
                "evidence_type": modality,
                "chunk_id": record.chunk_id,
                "status": str(record.status),
                "start": _round_time(segment[0]),
                "end": _round_time(segment[1]),
            },
            seen,
        )
        table = AUDIO_EVENT_SIGNALS if modality == "audio" else VISUAL_EVENT_SIGNALS
        for event in record.events:
            if not isinstance(event, Mapping):
                continue
            signal = table.get(str(event.get("type", "")))
            if signal not in KNOWN_SIGNALS:
                continue
            try:
                event_start = _finite_float(event.get("start"), "record_event.start")
                event_end = _finite_float(event.get("end"), "record_event.end")
            except (TypeError, ValueError):
                continue
            event_segment = _overlap(event_start, event_end, refined.start, refined.end)
            if event_segment is None or not _segment_covered(event_segment, verified, gaps):
                continue
            signals.add(signal)
            _add_ref(
                refs,
                {
                    "type": "record_event",
                    "record_id": record.record_id,
                    "evidence_type": modality,
                    "signal": signal,
                    "start": _round_time(event_segment[0]),
                    "end": _round_time(event_segment[1]),
                    "record_status": str(record.status),
                },
                seen,
            )
    return signals, refs, uncertainty


def _readable_signals(signals: Iterable[str]) -> list[str]:
    values = set(signals)
    return [SIGNAL_LABELS[signal] for signal in SIGNAL_ORDER if signal in values]


def _build_tags(signals: Iterable[str], settings: MetadataConfig) -> tuple[list[str], list[str]]:
    values = set(signals)
    tags: list[str] = []
    for signal in SIGNAL_ORDER:
        if signal not in values:
            continue
        tag = _normalise_tag(SIGNAL_TAGS[signal])
        if tag and tag not in tags:
            tags.append(tag)
    tags = tags[: settings.max_tags]
    hashtags = [f"#{tag}" for tag in tags[: settings.max_hashtags]]
    return tags, hashtags


def _make_title(
    refined: RefinedCandidate,
    words: Sequence[Mapping[str, Any]],
    signals: Iterable[str],
    settings: MetadataConfig,
) -> str:
    parts: list[str] = []
    if words:
        excerpt = " ".join(str(word["text"]) for word in words[: settings.title_excerpt_words])
        if excerpt:
            parts.append(f'transcript excerpt: "{excerpt}"')
    parts.extend(_readable_signals(signals))
    if not parts:
        title = "Clip segment with limited evidence"
    elif settings.include_time_range:
        title = f"Clip {refined.start:.2f}-{refined.end:.2f}s: " + "; ".join(parts[:3])
    else:
        title = "Clip: " + "; ".join(parts[:3])
    return title[:160]


def _make_description(
    refined: RefinedCandidate,
    words: Sequence[Mapping[str, Any]],
    signals: Iterable[str],
    uncertainty: Sequence[str],
    settings: MetadataConfig,
) -> str:
    sentences = [f"This clip spans {refined.start:.2f}-{refined.end:.2f}s."]
    if words:
        excerpt = " ".join(str(word["text"]) for word in words[: settings.description_excerpt_words])
        if excerpt:
            sentences.append(f"Supplied transcript words inside the clip: {excerpt}.")
    labels = _readable_signals(signals)
    if labels:
        sentences.append("Supported evidence: " + ", ".join(labels) + ".")
    elif not words:
        sentences.append(
            "No supported transcript or positive audio/visual evidence was available for this interval."
        )
    if str(refined.coverage.get("status", "unknown")) != "verified":
        sentences.append("Timeline coverage was not fully verified; gaps remain uncertain.")
    sentences.append("Descriptors use supplied evidence only; no semantic interpretation is inferred.")
    if uncertainty and len(" ".join(sentences)) < 360:
        sentences.append("Review the listed uncertainty reasons before publishing.")
    return " ".join(sentences)[:600]


def _make_hook(
    words: Sequence[Mapping[str, Any]],
    signals: Iterable[str],
    settings: MetadataConfig,
) -> tuple[str, str, bool, list[str]]:
    if len(words) >= settings.min_transcript_words_for_hook:
        transcript_text = " ".join(str(word["text"]) for word in words)
        extracted = extract_hook(transcript_text)
        if (
            hook_supported(extracted, transcript_text)
            and 4 <= len(extracted.split()) <= settings.max_hook_words
        ):
            return (
                "transcript_extract",
                extracted[:160],
                True,
                ["curation.extract_hook", "curation.hook_supported", "transcript_words_in_clip"],
            )
    labels = _readable_signals(signals)[:3]
    if labels:
        text = "Clip moment with " + ", ".join(labels)
        return ("generated_caption", text[:160], False, sorted(signals))
    return ("unavailable", "", False, [])


def _confidence(
    refined: RefinedCandidate,
    words: Sequence[Mapping[str, Any]],
    signals: Iterable[str],
    record_ids: set[str],
) -> dict[str, Any]:
    coverage_status = str(refined.coverage.get("status", "unknown"))
    event_signals = {item for item in signals if item in {"audio_peak", "audio_level_change", "visual_scene_change", "audio_activity", "visual_activity", "buildup", "core", "aftermath"}}
    score = 0.0
    if coverage_status == "verified":
        score += 0.25
    if words:
        score += 0.25 if len(words) >= 4 else 0.1
    score += min(0.25, 0.08 * len(record_ids))
    score += min(0.25, 0.09 * len(event_signals))
    level = "high" if score >= 0.75 else "medium" if score >= 0.45 else "low" if score >= 0.2 else "none"
    return {
        "level": level,
        "score": round(score, 6),
        "basis": "measured coverage and supplied evidence only; not semantic confidence",
        "signals": sorted(signals),
        "reasons": [
            f"coverage_status={coverage_status}",
            f"transcript_words_in_clip={len(words)}",
            f"positive_record_count={len(record_ids)}",
            f"event_signal_count={len(event_signals)}",
        ],
    }


def _metadata_validation(
    refined: RefinedCandidate,
    confidence: Mapping[str, Any],
    uncertainty: Sequence[str],
) -> dict[str, Any]:
    refined_status = str(refined.validation.get("status", "unknown"))
    coverage_status = str(refined.coverage.get("status", "unknown"))
    if refined_status == "invalid":
        status = "invalid"
    elif refined_status == "incomplete" or coverage_status != "verified":
        status = "incomplete"
    elif confidence.get("level") in {"none", "low"}:
        status = "uncertain"
    else:
        status = "valid"
    return {
        "status": status,
        "checks": [
            "refined_interval",
            "duration",
            "source_provenance",
            "evidence_filtering",
            "serializable",
        ],
        "refinement_status": refined_status,
        "coverage_status": coverage_status,
        "reasons": sorted(set(uncertainty)),
    }


def _build_metadata_one(
    refined: RefinedCandidate,
    index: _MetadataIndex,
    settings: MetadataConfig,
    diagnostics: list[str],
) -> ClipMetadata:
    prefix = refined.candidate_id
    signals: set[str] = set()
    refs: list[dict[str, Any]] = []
    uncertainty: list[str] = []

    words: list[dict[str, Any]] = []
    transcript_seen: set[tuple[str, str, str, str, float, float]] = set()
    for transcript in index.transcripts:
        selected = _clip_words(
            refined,
            transcript,
            diagnostics,
            prefix,
            index.word_indexes.get(id(transcript)),
        )
        if not selected:
            continue
        words.extend(selected)
        signals.add("transcript")
        _add_ref(
            refs,
            {
                "type": "transcript",
                "source_id": transcript.source_id,
                "source_identity": dict(transcript.source_identity),
                "origin": transcript.origin,
                "language": transcript.language,
                "word_count": len(selected),
                "start": _round_time(selected[0]["start"]),
                "end": _round_time(selected[-1]["end"]),
                "excerpt": " ".join(str(item["text"]) for item in selected[: settings.max_excerpt_words]),
            },
            transcript_seen,
        )
    words = sorted(words, key=lambda word: (word["start"], word["end"], word["text"]))

    event_signals, event_refs, event_uncertainty = _event_evidence(refined, index, diagnostics, prefix)
    record_signals, record_refs, record_uncertainty = _record_evidence(refined, index, diagnostics, prefix)
    signals.update(event_signals)
    signals.update(record_signals)
    refs.extend(event_refs)
    refs.extend(record_refs)
    uncertainty.extend(event_uncertainty)
    uncertainty.extend(record_uncertainty)

    ref_seen = {_ref_key(item) for item in refs}
    _add_ref(
        refs,
        {
            "type": "refinement",
            "refinement_id": refined.refinement_id,
            "candidate_id": refined.candidate_id,
            "start": _round_time(refined.start),
            "end": _round_time(refined.end),
            "validation_status": str(refined.validation.get("status", "unknown")),
            "coverage_status": str(refined.coverage.get("status", "unknown")),
        },
        ref_seen,
    )
    refs.sort(key=lambda item: canonical_hash(item))

    if str(refined.coverage.get("status", "unknown")) != "verified":
        uncertainty.append("supporting timeline coverage was not fully verified")
    if not words:
        uncertainty.append("no word-timed transcript fell fully inside the refined clip")
    record_ids = {str(item.get("record_id", "")) for item in refs if item.get("type") == "record"}
    record_ids.discard("")
    if not record_ids:
        uncertainty.append("no positive evidence record overlapped a verified clip interval")
    if not event_signals:
        uncertainty.append("no supported contextual event observations or regions described the clip")
    if str(refined.validation.get("status", "unknown")) != "valid":
        uncertainty.append("the refined candidate validation status was not valid")
    uncertainty = sorted(set(uncertainty))

    tags, hashtags = _build_tags(signals, settings)
    hook_kind, hook_text, hook_is_quote, hook_basis = _make_hook(words, signals, settings)
    confidence = _confidence(refined, words, signals, record_ids)
    validation = _metadata_validation(refined, confidence, uncertainty)
    excerpt = " ".join(str(word["text"]) for word in words[: settings.max_excerpt_words])

    rationale = [
        f"described interval came from refined candidate {refined.refinement_id}",
        f"transcript words used only when fully inside {refined.start:.6f}-{refined.end:.6f}s",
        "timestamps, event roles and evidence statuses were taken from Stage 2-6 records",
        "generated descriptors are not semantic, emotional, narrative or quality claims",
    ]
    if not words and not signals:
        rationale.append("insufficient support retained a conservative fallback")

    record = ClipMetadata(
        candidate_id=refined.candidate_id,
        refinement_id=refined.refinement_id,
        source_identity=dict(refined.source_identity),
        start=refined.start,
        end=refined.end,
        duration=refined.duration,
        title=_make_title(refined, words, signals, settings),
        description=_make_description(refined, words, signals, uncertainty, settings),
        tags=tags,
        hashtags=hashtags,
        hook_kind=hook_kind,
        hook_text=hook_text,
        hook_is_spoken_quote=hook_is_quote,
        hook_basis=hook_basis,
        transcript_excerpt=excerpt,
        evidence_refs=refs,
        rationale=rationale,
        confidence=confidence,
        uncertainty={"reasons": uncertainty},
        validation=validation,
        diagnostics=[item for item in diagnostics if item.startswith(f"{prefix}:")],
        parameters=settings.to_dict(),
    )
    return record.validate()


def generate_metadata(
    refinements: Any,
    *,
    events: Iterable[Any] = (),
    evidence_records: Iterable[Any] = (),
    transcripts: Iterable[Any] = (),
    config: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> MetadataResult:
    """Generate one validated metadata record per refined clip candidate."""
    settings = MetadataConfig.from_mapping(config)
    diagnostics: list[str] = []
    refined_records = _coerce_refinements(refinements, diagnostics)
    event_records = _coerce_events(events, diagnostics)
    evidence_record_list = _coerce_records(evidence_records, diagnostics)
    transcript_list = _coerce_transcripts(transcripts, diagnostics)
    index = _MetadataIndex.build(event_records, evidence_record_list, transcript_list)

    results: list[ClipMetadata] = []
    cancelled = False
    for refined in refined_records:
        if cancel is not None and cancel():
            cancelled = True
            diagnostics.insert(0, f"cancelled before {refined.candidate_id}")
            break
        results.append(_build_metadata_one(refined, index, settings, diagnostics))
    results.sort(key=lambda item: (item.start, item.end, item.candidate_id, item.metadata_id))
    fallback_count = sum(
        1 for item in results if not item.evidence_refs or item.confidence.get("level") in {"none", "low"}
    )
    return MetadataResult(
        candidates=results,
        diagnostics=sorted(set(diagnostics)),
        parameters=settings.to_dict(),
        evaluated_count=len(results),
        generated_count=len(results) - fallback_count,
        fallback_count=fallback_count,
        cancelled=cancelled,
    )


def generate_from_result(
    result: Any,
    *,
    events: Iterable[Any] = (),
    evidence_records: Iterable[Any] = (),
    transcripts: Iterable[Any] = (),
    config: Mapping[str, Any] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> MetadataResult:
    """Generate metadata from a Stage 6 RefinementResult object or document."""
    return generate_metadata(
        result,
        events=events,
        evidence_records=evidence_records,
        transcripts=transcripts,
        config=config,
        cancel=cancel,
    )


def metadata_documents(values: Iterable[Any]) -> tuple[list[ClipMetadata], list[str]]:
    """Coerce and validate serialized metadata records."""
    records: list[ClipMetadata] = []
    diagnostics: list[str] = []
    for value in values:
        if isinstance(value, ClipMetadata):
            records.append(copy.deepcopy(value).validate())
        elif isinstance(value, Mapping):
            try:
                records.append(ClipMetadata.from_dict(value))
            except (KeyError, TypeError, ValueError) as exc:
                diagnostics.append(f"ignored invalid metadata record: {exc}")
        else:
            diagnostics.append("ignored invalid metadata record")
    return records, diagnostics
