"""Stage 9 adapter from the Stage 2-8 foundations to the existing application.

This module is deliberately additive. It keeps Stage documents separate from
the legacy ``smart.find`` clip schema, writes only to ``DATA/timeline``, and
returns complete provenance in a serializable report. It performs no model
download, no Ollama call, no network inference and no render or queue change.
"""
from __future__ import annotations

import copy
import json
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import boundary_refinement
import candidate_funnel
import candidate_ranking
import clip_metadata
import curation
import event_continuity
import excite
from media_probe import MediaProbeError, probe_media
from media_probe import source_identity as build_source_identity
from timeline import DEFAULT_CHUNK_SECONDS, DEFAULT_OVERLAP_SECONDS
from timeline_checkpoint import (
    CheckpointError,
    TimelineSession,
    canonical_hash,
    clear_checkpoint_deltas,
    default_checkpoint_path,
    load_checkpoint,
    resume_or_create,
    save_checkpoint,
    save_checkpoint_delta,
)
from timeline_evidence import apply_chunk_result, default_extractors, extract_chunk_records, process_chunk

ENGINE_VERSION = "secretclipping-stage9-adapter-1"
EVIDENCE_SCHEMA_VERSION = 1
STATUS_KEYS = ("coverage", "diagnostics", "candidate_count", "chunk", "retry")

Progress = Callable[[float, str], None]
Cancel = Callable[[], bool]
ExtractorMap = Mapping[str, Callable[[Mapping[str, Any], Any, dict[str, Any]], Any]]
_LOCAL = threading.local()


@dataclass
class StageCandidate:
    """One refined Stage 6/7 result paired with its supporting Stage records."""

    start: float
    end: float
    ranking_score: float
    refinement: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    evidence_records: list[dict[str, Any]] = field(default_factory=list)
    event_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-safe description without rewriting Stage documents."""
        return {
            "start": self.start,
            "end": self.end,
            "ranking_score": self.ranking_score,
            "refinement": copy.deepcopy(self.refinement),
            "metadata": copy.deepcopy(self.metadata),
            "evidence_records": copy.deepcopy(self.evidence_records),
            "event_ids": list(self.event_ids),
        }


@dataclass
class PipelineResult:
    """Complete Stage 2-7 outcome with honest coverage and failure reporting."""

    candidates: list[StageCandidate] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)
    complete: bool = False
    cancelled: bool = False


def _remember(result: PipelineResult) -> PipelineResult:
    """Keep a per-thread copy for status reporting when no clip survives filtering."""
    try:
        _LOCAL.report = copy.deepcopy(result.report)
    except (TypeError, ValueError):
        _LOCAL.report = {"engine_version": ENGINE_VERSION, "diagnostics": ["status snapshot unavailable"]}
    return result


def _notify(progress: Progress | None, fraction: float, message: str) -> None:
    if progress is None:
        return
    progress(max(0.0, min(1.0, float(fraction))), str(message))


def _finite(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return float(default)
    return number if number == number and abs(number) != float("inf") else float(default)


def session_id_for(identity: Mapping[str, Any]) -> str:
    """Return a deterministic alphanumeric checkpoint id for one source identity."""
    return canonical_hash(dict(identity))[:24]


def evidence_path(checkpoint_path: Any) -> Path:
    """Return the dedicated evidence sidecar beside a timeline checkpoint."""
    target = Path(checkpoint_path)
    return target.with_name(target.stem + ".evidence.json")


def _expected_envelope(identity: Mapping[str, Any], settings: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source_hash": canonical_hash(dict(identity)),
        "settings_hash": canonical_hash(dict(settings)),
        "engine_version": ENGINE_VERSION,
    }


def evidence_segment_path(path: Path, chunk_id: Any) -> Path:
    """Return the atomic per-chunk evidence segment beside a full sidecar."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(chunk_id))
    if not safe:
        raise CheckpointError("chunk_id must not be empty")
    return path.with_name(f"{path.stem}.{safe}.json")


def _evidence_records_from_document(
    document: Any,
    expected: Mapping[str, Any],
    label: str,
) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(document, dict):
        return [], f"Stage evidence {label} is not an object"
    try:
        body = dict(document["body"])
        if int(document.get("schema_version", -1)) != EVIDENCE_SCHEMA_VERSION:
            return [], f"Stage evidence {label} has an unsupported schema"
        if str(document.get("body_hash", "")) != canonical_hash(body):
            return [], f"Stage evidence {label} hash mismatch"
        if any(body.get(key) != value for key, value in expected.items()):
            return [], f"Stage evidence {label} belongs to a different source or settings"
        records = body["records"]
        if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
            return [], f"Stage evidence {label} records are malformed"
        return records, None
    except (KeyError, TypeError, ValueError, CheckpointError) as exc:
        return [], f"Stage evidence {label} invalid: {exc}"


def _load_evidence(path: Path, expected: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    candidates: list[tuple[str, Path]] = []
    if path.is_file():
        candidates.append(("sidecar", path))
    try:
        segments = sorted(path.parent.glob(f"{path.stem}.*.json"))
    except OSError:
        segments = []
    candidates.extend(("segment " + item.stem.split(".")[-1], item) for item in segments)
    if not candidates:
        return [], ["no Stage evidence sidecar yet"]
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for label, item in candidates:
        try:
            document = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            warnings.append(f"Stage evidence {label} unreadable: {exc}")
            continue
        parsed, warning = _evidence_records_from_document(document, expected, label)
        if warning:
            warnings.append(warning)
            continue
        for record in parsed:
            key = str(record.get("record_id") or canonical_hash(record))
            if key in seen:
                continue
            seen.add(key)
            records.append(record)
    records.sort(
        key=lambda item: (
            str(item.get("chunk_id", "")),
            float(item.get("start", 0.0) or 0.0),
            str(item.get("record_id", "")),
        )
    )
    return copy.deepcopy(records), warnings


def _write_evidence_document(path: Path, body: dict[str, Any]) -> None:
    document = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "body": body,
        "body_hash": canonical_hash(body),
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".{path.name}.tmp.{uuid.uuid4().hex}"
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except Exception:
        temp.unlink(missing_ok=True)
        raise


def _save_evidence(path: Path, records: Sequence[Mapping[str, Any]], expected: Mapping[str, Any]) -> None:
    body = {**dict(expected), "records": [dict(item) for item in records]}
    _write_evidence_document(path, body)


def _save_evidence_segment(
    path: Path,
    chunk_id: str,
    records: Sequence[Mapping[str, Any]],
    expected: Mapping[str, Any],
) -> None:
    body = {**dict(expected), "chunk_id": str(chunk_id), "records": [dict(item) for item in records]}
    _write_evidence_document(evidence_segment_path(path, chunk_id), body)


def _clear_evidence_segments(path: Path) -> int:
    removed = 0
    patterns = (f"{path.stem}.*.json", f".{path.stem}.*.tmp.*")
    for pattern in patterns:
        for item in path.parent.glob(pattern):
            if item == path:
                continue
            try:
                item.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _failure(diagnostics: list[str], message: str, complete: bool = False) -> PipelineResult:
    diagnostics.append(str(message)[:1000])
    return _remember(
        PipelineResult(
            report={
                "engine_version": ENGINE_VERSION,
                "complete": complete,
                "diagnostics": sorted(set(diagnostics)),
            },
            complete=False,
        )
    )


def _records_by_chunk(records: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        chunk_id = record.get("chunk_id")
        if isinstance(chunk_id, str):
            grouped.setdefault(chunk_id, []).append(dict(record))
    return grouped


def _overlap(interval: Mapping[str, Any], start: float, end: float) -> bool:
    try:
        return float(interval["start"]) < end and float(interval["end"]) > start
    except (KeyError, TypeError, ValueError):
        return False


def _bounded(value: Any, ceiling: float = 1.0) -> float:
    number = _finite(value, 0.0)
    return round(max(0.0, min(ceiling, number)), 6)


def legacy_features(
    evidence_records: Sequence[Mapping[str, Any]],
    words: Sequence[Mapping[str, Any]],
    start: float,
    end: float,
) -> dict[str, float]:
    """Map measured Stage evidence onto the unchanged learned feature names."""
    duration = max(0.001, end - start)
    features: dict[str, float] = {}
    audio_strength: list[float] = []
    visual_strength: list[float] = []
    scene_changes = 0
    for record in evidence_records:
        if record.get("status") != "ok":
            continue
        for event in record.get("events", []):
            if not isinstance(event, Mapping) or not _overlap(event, start, end):
                continue
            if record.get("evidence_type") == "audio" and event.get("type") in ("peak", "quiet_to_loud"):
                strength = event.get("max_rms", event.get("to_rms", event.get("rms")))
                audio_strength.append(_bounded(_finite(strength, 0.0) / 0.2))
            if record.get("evidence_type") == "visual" and event.get("type") == "activity_burst":
                visual_strength.append(_bounded(_finite(event.get("mean_abs_diff"), 0.0) / 10.0))
            if record.get("evidence_type") == "visual" and event.get("type") == "scene_change":
                scene_changes += 1
    if audio_strength:
        features["loud"] = round(min(1.0, sum(audio_strength) / max(1.0, duration / 2.0)), 6)
    if visual_strength:
        features["motion"] = round(min(1.0, sum(visual_strength) / max(1.0, duration / 2.0)), 6)
    if scene_changes:
        features["cuts"] = _bounded(scene_changes / max(1.0, duration / 2.0))
    if words:
        features["words"] = _bounded(excite.window_score(list(words), end - start))
    return features


def build_legacy_clip(
    candidate: StageCandidate,
    *,
    report: Mapping[str, Any],
    words: Sequence[Mapping[str, Any]],
    language: str | None,
    brief: str,
) -> dict[str, Any] | None:
    """Convert one Stage result into the frozen legacy candidate schema."""
    text_words = [dict(item) for item in words]
    text = " ".join(str(item.get("text", "")) for item in text_words)
    metadata = candidate.metadata
    title = str(metadata.get("title") or "Evidence-grounded moment")[:90]
    hook = str(metadata.get("hook_text") or "").strip()[:80]
    if not hook and text:
        hook = curation.extract_hook(text)[:80]
    features = legacy_features(candidate.evidence_records, text_words, candidate.start, candidate.end)
    rank = _bounded(candidate.ranking_score)
    score = round(rank * 100)
    focus = curation.focus_match(brief, text) if brief else None
    evidence_count = len({item.get("record_id") for item in candidate.evidence_records})
    return {
        "start": round(float(candidate.start), 6),
        "end": round(float(candidate.end), 6),
        "rank": rank,
        "score": score,
        "title": title,
        "hook": hook,
        "transcript": text,
        "language": language,
        "words": text_words,
        "features": features,
        "reason": (
            f"Evidence-grounded moment · {len(candidate.event_ids)} events · "
            f"{evidence_count} verified records"
        ),
        "focus_match": focus,
        "kind": str(metadata.get("hook_kind") or "other")[:40],
        "stage_report": copy.deepcopy(dict(report)),
        "stage": {
            "metadata_id": metadata.get("metadata_id", ""),
            "refinement_id": candidate.refinement.get("refinement_id", ""),
            "candidate_id": candidate.refinement.get("candidate_id", ""),
            "evidence_refs": copy.deepcopy(candidate.refinement.get("supporting_evidence_refs", [])),
            "event_ids": list(candidate.event_ids),
        },
    }


def status_fields(found: Sequence[Any]) -> dict[str, Any]:
    """Return only the additive status fields allowed by the frozen API contract."""
    report: Mapping[str, Any] | None = None
    for item in found or []:
        if isinstance(item, Mapping) and isinstance(item.get("stage_report"), Mapping):
            report = item["stage_report"]
            break
    if report is None:
        report = getattr(_LOCAL, "report", None)
    if report is None:
        return {}
    return {key: copy.deepcopy(report[key]) for key in STATUS_KEYS if key in report}


def run_pipeline(
    source: Any,
    *,
    data_dir: Any,
    duration: Any = None,
    length: float = 60.0,
    min_len: float | None = None,
    motion: bool = True,
    language: str | None = None,
    profile: str = curation.DEFAULT_PROFILE,
    brief: str = "",
    includes: Sequence[str] = (),
    excludes: Sequence[str] = (),
    transcript_words: Sequence[Mapping[str, Any]] | None = None,
    chunk_size: float = DEFAULT_CHUNK_SECONDS,
    overlap: float = DEFAULT_OVERLAP_SECONDS,
    stage_config: Mapping[str, Any] | None = None,
    target_count: int | None = None,
    session_id: str | None = None,
    extractors: ExtractorMap | None = None,
    cancel: Cancel | None = None,
    progress: Progress | None = None,
) -> PipelineResult:
    """Run Stage 2 timeline through Stage 7 metadata over one local source."""
    diagnostics: list[str] = []
    if _finite(length, 0.0) <= 0:
        return _failure(diagnostics, "Stage engine requires a positive clip length")
    try:
        info = probe_media(source)
    except (MediaProbeError, OSError, ValueError) as exc:
        return _failure(diagnostics, f"Stage engine could not probe source: {exc}")
    identity = build_source_identity(source, info)
    if identity.get("path") is None:
        return _failure(diagnostics, "Stage engine source identity has no path")
    source_duration = info.duration if info.duration > 0 else _finite(duration, 0.0)
    if source_duration <= 0:
        return _failure(diagnostics, "Stage engine source has no usable duration")
    if duration is not None and abs(_finite(duration, source_duration) - source_duration) > 1.0:
        diagnostics.append("source duration differs from probe; Stage engine uses probe duration")

    config = copy.deepcopy(dict(stage_config or {}))
    settings: dict[str, Any] = {
        "chunk_size": float(chunk_size),
        "overlap": float(overlap),
        "engine_version": ENGINE_VERSION,
        "length": float(length),
        "min_len": float(min_len) if min_len is not None else None,
        "motion": bool(motion),
        "language": language,
        "profile": str(profile),
        "brief": str(brief),
        "includes": [str(item) for item in includes],
        "excludes": [str(item) for item in excludes],
        "stage_config": config,
    }
    sid = session_id or session_id_for(identity)
    if session_id is None and str(profile) == "strong_moment":
        sid = sid + "sm"  # keep Strong Moment checkpoints separate from preserved checkpoints
    elif session_id is None and str(profile) == "best_viral_moments":
        sid = sid + "bvm"  # keep Best Viral Moments checkpoints separate from other profiles
    if not sid.isalnum():
        return _failure(diagnostics, "Stage engine session_id must be alphanumeric")
    checkpoint_path = default_checkpoint_path(data_dir, sid)
    expected = _expected_envelope(identity, settings)

    try:
        resumed = resume_or_create(
            checkpoint_path,
            identity,
            source_duration,
            chunk_size,
            overlap,
            settings,
            ENGINE_VERSION,
        )
        session = resumed.session
        diagnostics.extend(resumed.warnings)
    except CheckpointError as exc:
        diagnostics.append(f"Stage checkpoint rejected; starting fresh: {exc}")
        session = TimelineSession.create(identity, source_duration, chunk_size, overlap, settings, ENGINE_VERSION)
        try:
            save_checkpoint(checkpoint_path, session, allow_replace=True, replace_corrupt=True)
        except CheckpointError as save_exc:
            return _failure(diagnostics, f"Stage checkpoint could not be written: {save_exc}")

    sidecar = evidence_path(checkpoint_path)
    records, evidence_warnings = _load_evidence(sidecar, expected)
    diagnostics.extend(evidence_warnings)
    if evidence_warnings:
        session = TimelineSession.create(identity, source_duration, chunk_size, overlap, settings, ENGINE_VERSION)
        records = []
        try:
            save_checkpoint(checkpoint_path, session, allow_replace=True, replace_corrupt=True)
        except CheckpointError as save_exc:
            return _failure(diagnostics, f"Stage checkpoint could not be reset: {save_exc}")

    try:
        checkpoint_base_hash = load_checkpoint(
            checkpoint_path,
            expected_source=identity,
            expected_settings=settings,
        ).payload_hash
    except CheckpointError as exc:
        return _failure(diagnostics, f"Stage checkpoint could not be prepared for incremental writes: {exc}")

    work = session.recovery_work()
    chunk_results: list[dict[str, Any]] = []
    active_extractors = dict(extractors or default_extractors())
    if not motion:
        active_extractors.pop("visual", None)
    cancelled = False
    if work:
        # Bounded look-ahead keeps two local extractions busy while coverage,
        # checkpoints and evidence are still applied strictly in timeline order.
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending: dict[str, Any] = {}
            next_index = 0

            def submit(index: int) -> None:
                chunk_id = work[index]
                pending[chunk_id] = pool.submit(
                    extract_chunk_records,
                    session,
                    chunk_id,
                    active_extractors,
                    info,
                )

            while next_index < min(2, len(work)):
                submit(next_index)
                next_index += 1
            for index, chunk_id in enumerate(work):
                if cancel is not None and cancel():
                    cancelled = True
                    diagnostics.append(f"cancelled before Stage chunk {chunk_id}")
                    for future in pending.values():
                        future.cancel()
                    break
                records_for_chunk, errors_for_chunk = pending.pop(chunk_id).result()
                if next_index < len(work):
                    submit(next_index)
                    next_index += 1
                try:
                    outcome = apply_chunk_result(
                        session,
                        chunk_id,
                        records_for_chunk,
                        errors_for_chunk,
                        checkpoint_path=checkpoint_path,
                        checkpoint_base_hash=checkpoint_base_hash,
                    )
                except Exception as exc:  # noqa: BLE001 - one bad chunk must become a recorded gap
                    diagnostics.append(f"Stage chunk {chunk_id} failed: {exc}"[:1000])
                    continue
                chunk_results.append(
                    {
                        "chunk_id": chunk_id,
                        "status": outcome.status,
                        "record_count": len(outcome.records),
                        "errors": list(outcome.errors),
                    }
                )
                diagnostics.extend(f"Stage chunk {chunk_id}: {error}" for error in outcome.errors)
                records.extend(record.to_dict() for record in outcome.records)
                try:
                    _save_evidence_segment(
                        sidecar,
                        chunk_id,
                        [record.to_dict() for record in outcome.records],
                        expected,
                    )
                except (OSError, ValueError, CheckpointError) as exc:
                    diagnostics.append(f"Stage evidence segment could not be written: {exc}")
                _notify(
                    progress,
                    0.25 * (index + 1) / max(1, len(work)),
                    f"Verifying timeline chunk {index + 1}/{len(work)}",
                )
    if not work:
        _notify(progress, 0.25, "Reusing verified Stage timeline coverage")

    try:
        save_checkpoint(checkpoint_path, session, allow_replace=True)
        clear_checkpoint_deltas(checkpoint_path)
    except CheckpointError as exc:
        diagnostics.append(f"Stage checkpoint could not be normalized: {exc}"[:1000])
    try:
        _save_evidence(sidecar, records, expected)
        _clear_evidence_segments(sidecar)
    except (OSError, ValueError, CheckpointError) as exc:
        diagnostics.append(f"Stage evidence sidecar could not be normalized: {exc}"[:1000])

    coverage = session.progress()
    report: dict[str, Any] = {
        "engine_version": ENGINE_VERSION,
        "session_id": sid,
        "source_identity": copy.deepcopy(identity),
        "coverage": coverage,
        "diagnostics": diagnostics,
        "chunk": {
            "planned": len(session.plan.chunks),
            "processed": len(chunk_results),
            "chunk_size": float(chunk_size),
            "overlap": float(overlap),
            "motion": bool(motion),
        },
        "retry": {
            "recovery_work": len(work),
            "processed": len(chunk_results),
            "failed": sum(1 for item in chunk_results if item["status"] == "failed"),
            "cancelled": cancelled,
        },
        "evidence": {
            "record_count": len(records),
            "record_ids": [str(item.get("record_id", "")) for item in records],
            "evidence_types": sorted({str(item.get("evidence_type", "")) for item in records}),
            "statuses": sorted({str(item.get("status", "")) for item in records}),
            "chunk_results": chunk_results,
        },
    }

    if cancelled or not coverage.get("complete") or report["retry"]["failed"]:
        report["diagnostics"] = sorted(set(report["diagnostics"] + ["Stage output withheld: timeline coverage is not complete"]))
        return _remember(PipelineResult(report=report, complete=False, cancelled=cancelled))

    try:
        event_config = dict(config.get("events") or {})
        event_config.setdefault("max_event_seconds", float(length))
        event_result = event_continuity.build_events_from_session(
            session,
            _records_by_chunk(records),
            config=event_config,
        )
        events = event_result.events
        event_docs = [event.to_dict() for event in events]
        report["events"] = {
            "count": len(events),
            "event_ids": [str(item.get("event_id", "")) for item in event_docs],
            "observation_count": event_result.observation_count,
            "duplicate_observations_dropped": event_result.duplicate_observations_dropped,
            "coverage_gap_count": event_result.coverage_gap_count,
            "diagnostics": list(event_result.diagnostics),
        }
        _notify(progress, 0.45, f"Constructed {len(events)} bounded context events")

        low = _finite(min_len, float(length) / 2.0)
        low = min(max(0.0, low), float(length))
        transcripts: list[dict[str, Any]] = []
        if transcript_words:
            transcripts.append(
                {
                    "source_identity": copy.deepcopy(identity),
                    "source_id": sid,
                    "origin": "provided timed transcript",
                    "language": language,
                    "words": [dict(item) for item in transcript_words],
                }
            )
        discovery_config = {"max_candidate_seconds": float(length), "min_candidate_seconds": 0.25}
        discovery_config.update(dict(config.get("discovery") or {}))
        ranking_config = {"preferred_min_seconds": low, "preferred_max_seconds": float(length)}
        profile_config = curation.ranking_config(str(profile))
        if profile_config:
            ranking_config.update(profile_config)
        ranking_config.update(dict(config.get("ranking") or {}))
        if str(profile) == "best_viral_moments":
            import viral_moment_strategy
            ranked = viral_moment_strategy.discover_and_rank(
                events,
                records=records,
                transcript_words=transcript_words,
                discovery_config=discovery_config,
                ranking_config=ranking_config,
                source_identity=identity,
                source_duration=source_duration,
                length=float(length),
                min_len=low,
                brief=brief,
                includes=includes,
                excludes=excludes,
                cancel=cancel,
            )
        else:
            ranked = candidate_ranking.discover_and_rank(
                events,
                discovery_config=discovery_config,
                ranking_config=ranking_config,
                source_identity=identity,
                cancel=cancel,
            )
        ranked_doc = ranked.to_dict()
        report["candidates"] = {
            "discovered": len(ranked.candidates),
            "evaluated": ranked.evaluated_count,
            "discarded": len(ranked_doc.get("discarded", [])),
            "diagnostics": list(ranked_doc.get("diagnostics", [])),
        }
        if ranked.parameters.get("strategy"):
            report["candidates"]["strategy"] = str(ranked.parameters["strategy"])
        _notify(progress, 0.65, f"Ranked {len(ranked.candidates)} evidence-grounded candidates")

        funnel_config = config.get("funnel")
        if isinstance(funnel_config, Mapping) and "enabled" in funnel_config:
            funnel_enabled = bool(funnel_config.get("enabled"))
        else:
            funnel_enabled = (target_count is not None and int(target_count) > 0) or (
                isinstance(funnel_config, Mapping)
                and bool(funnel_config.get("enabled", False))
            )
        funnel: candidate_funnel.CandidateFunnel | None = None
        working_ranked: Any = ranked
        if funnel_enabled:
            funnel = candidate_funnel.CandidateFunnel(
                events=events,
                evidence_records=records,
                transcript_words=transcript_words,
                source_duration=source_duration,
                clip_length=float(length),
                target_count=int(target_count) if target_count is not None else None,
                config=funnel_config,
                progress=progress,
                cancel=cancel,
            )
            prepared = funnel.prepare(ranked)
            report["funnel"] = prepared.report
            report["candidates"]["funnel_input"] = len(ranked.candidates)
            working_ranked = candidate_ranking.CandidateRankingResult(
                candidates=prepared.candidates,
                discarded=list(ranked_doc.get("discarded", [])),
                diagnostics=list(ranked_doc.get("diagnostics", [])),
                parameters=dict(ranked.parameters),
                evaluated_count=ranked.evaluated_count,
            )
        else:
            report["funnel"] = {
                "enabled": False,
                "target_count": target_count,
                "candidate_quota": None,
            }

        refined = boundary_refinement.refine_ranked_result(
            working_ranked,
            events=events,
            evidence_records=records,
            config=config.get("refinement"),
            source_duration=source_duration,
            cancel=cancel,
        )
        refinement_evaluated = refined.evaluated_count
        refinement_changed = refined.changed_count
        refinement_unchanged = refined.unchanged_count
        if funnel is not None:
            final_funnel = funnel.finalize(refined)
            report["funnel"] = final_funnel.report
            refined = final_funnel.refinement
        refined_doc = refined.to_dict()
        report["refinement"] = {
            "evaluated": refinement_evaluated,
            "changed": refinement_changed,
            "unchanged": refinement_unchanged,
            "diagnostics": list(refined_doc.get("diagnostics", [])),
        }
        if funnel is not None:
            report["refinement"]["final_selected"] = len(refined.candidates)
            report["refinement"]["evaluation_scope"] = "Stage A-D evidence funnel"
        _notify(progress, 0.8, f"Refined boundaries for {len(refined.candidates)} candidates")

        metadata = clip_metadata.generate_from_result(
            refined,
            events=events,
            evidence_records=records,
            transcripts=transcripts,
            config=config.get("metadata"),
            cancel=cancel,
        )
        metadata_doc = metadata.to_dict()
        report["metadata"] = {
            "generated": metadata.generated_count,
            "fallback": metadata.fallback_count,
            "diagnostics": list(metadata_doc.get("diagnostics", [])),
        }
        cancelled = cancelled or bool(ranked_doc.get("cancelled") or refined.cancelled or metadata.cancelled)
        report["retry"]["cancelled"] = cancelled
        if cancelled:
            report["diagnostics"] = sorted(set(report["diagnostics"] + ["Stage output withheld: pipeline was cancelled"]))
            return _remember(PipelineResult(report=report, complete=False, cancelled=True))

        records_by_id = {str(item.get("record_id", "")): dict(item) for item in records}
        metadata_by_id = {
            str(item.get("refinement_id", "")): dict(item)
            for item in metadata_doc.get("candidates", [])
            if isinstance(item, Mapping)
        }
        candidates: list[StageCandidate] = []
        for item in refined_doc.get("candidates", []):
            if not isinstance(item, Mapping):
                continue
            refinement_id = str(item.get("refinement_id", ""))
            evidence_refs = item.get("supporting_evidence_refs") or []
            supporting = [
                records_by_id[str(ref.get("record_id", ""))]
                for ref in evidence_refs
                if isinstance(ref, Mapping) and str(ref.get("record_id", "")) in records_by_id
            ]
            provenance = item.get("provenance") or {}
            event_ids = provenance.get("candidate_event_ids") if isinstance(provenance, Mapping) else None
            if not event_ids:
                event_ids = [
                    str(ref.get("event_id", ""))
                    for ref in item.get("contextual_event_refs") or []
                    if isinstance(ref, Mapping) and ref.get("event_id")
                ]
            candidates.append(
                StageCandidate(
                    start=_finite(item.get("start"), 0.0),
                    end=_finite(item.get("end"), 0.0),
                    ranking_score=_finite(provenance.get("ranking_score") if isinstance(provenance, Mapping) else None, 0.0),
                    refinement=dict(item),
                    metadata=metadata_by_id.get(refinement_id, {}),
                    evidence_records=supporting,
                    event_ids=[str(value) for value in event_ids or []],
                )
            )
        report["diagnostics"] = sorted(set(report["diagnostics"]))
        report["candidate_count"] = len(candidates)
        _notify(progress, 0.95, f"Prepared {len(candidates)} Stage-grounded candidates")
        return _remember(PipelineResult(candidates=candidates, report=report, complete=True))
    except (TypeError, ValueError, KeyError, CheckpointError) as exc:
        return _failure(report["diagnostics"] + [f"Stage pipeline failed: {exc}"], f"Stage pipeline failed: {exc}")
