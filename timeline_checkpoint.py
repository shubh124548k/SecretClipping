"""Atomic JSON checkpoints for the full-timeline foundation.

Checkpoints live in a caller-chosen file (``DATA/timeline/<job>.json`` via
``default_checkpoint_path``), never in the root ``DATA/*.json`` clip namespace.
They validate source identity, settings, engine version and plan parameters
before any completed chunk can be reused.
"""
from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from timeline import (
    DEFAULT_CHUNK_SECONDS,
    DEFAULT_OVERLAP_SECONDS,
    TimelinePlan,
    finite_decimal,
    plan_timeline,
)
from timeline_coverage import ChunkState, CoverageTracker

CHECKPOINT_SCHEMA_VERSION = 1
ENGINE_VERSION = "secretclipping-timeline-foundation-1"


class CheckpointError(RuntimeError):
    """Base class for unsafe, invalid or unusable timeline checkpoints."""


class CheckpointMissing(CheckpointError):
    pass


class CheckpointCorrupt(CheckpointError):
    pass


class SourceMismatch(CheckpointError):
    pass


class ParameterMismatch(CheckpointError):
    pass


@dataclass
class CheckpointResult:
    session: TimelineSession
    warnings: list[str]
    payload_hash: str = ""


def canonical_hash(value: Any) -> str:
    """Stable hash for JSON-compatible data; rejects NaN/infinity and custom objects."""
    import hashlib

    try:
        text = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise CheckpointError(f"value is not checkpoint-safe JSON: {exc}") from exc
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def default_checkpoint_path(data_dir: Any, session_id: str) -> Path:
    """Return a dedicated timeline checkpoint path below ``data_dir``."""
    if not isinstance(session_id, str) or not session_id.isalnum():
        raise CheckpointError("session_id must be alphanumeric")
    return Path(data_dir).resolve() / "timeline" / f"{session_id}.json"


@dataclass
class TimelineSession:
    source_identity: dict[str, Any]
    source_hash: str
    settings: dict[str, Any]
    settings_hash: str
    plan: TimelinePlan
    coverage: CoverageTracker
    engine_version: str = ENGINE_VERSION

    @classmethod
    def create(
        cls,
        source_identity: Mapping[str, Any],
        duration: Any,
        chunk_size: Any = DEFAULT_CHUNK_SECONDS,
        overlap: Any = DEFAULT_OVERLAP_SECONDS,
        settings: Mapping[str, Any] | None = None,
        engine_version: str = ENGINE_VERSION,
    ) -> TimelineSession:
        if not isinstance(source_identity, Mapping) or not source_identity:
            raise CheckpointError("source_identity must be a non-empty mapping")
        identity = dict(source_identity)
        config = dict(settings or {})
        plan = plan_timeline(duration, chunk_size, overlap)
        return cls(
            source_identity=identity,
            source_hash=canonical_hash(identity),
            settings=config,
            settings_hash=canonical_hash(config),
            plan=plan,
            coverage=CoverageTracker.from_plan(plan),
            engine_version=str(engine_version),
        )

    def parameters(self) -> dict[str, Any]:
        return {
            "duration": self.plan.duration,
            "chunk_size": self.plan.chunk_size,
            "overlap": self.plan.overlap,
            "plan_id": self.plan.plan_id,
            "engine_version": self.engine_version,
            "settings_hash": self.settings_hash,
        }

    def progress(self) -> dict[str, Any]:
        return self.coverage.progress()

    def recovery_work(self) -> list[str]:
        return self.coverage.recovery_work()

    def retry_all(self, include_hard_failures: bool = False) -> list[str]:
        return self.coverage.retry_all(include_hard_failures=include_hard_failures)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CHECKPOINT_SCHEMA_VERSION,
            "source_identity": self.source_identity,
            "source_hash": self.source_hash,
            "settings": self.settings,
            "settings_hash": self.settings_hash,
            "engine_version": self.engine_version,
            "parameters": self.parameters(),
            "plan": self.plan.to_dict(),
            "coverage": self.coverage.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TimelineSession:
        if int(data.get("schema_version", -1)) != CHECKPOINT_SCHEMA_VERSION:
            raise CheckpointCorrupt("unsupported checkpoint schema version")
        identity = data.get("source_identity")
        settings = data.get("settings", {})
        if not isinstance(identity, dict) or not identity:
            raise CheckpointCorrupt("checkpoint has no source identity")
        if not isinstance(settings, dict):
            raise CheckpointCorrupt("checkpoint settings must be an object")
        plan = TimelinePlan.from_dict(data["plan"], validate=True)
        coverage = CoverageTracker.from_dict(data["coverage"])
        if coverage.plan.to_dict() != plan.to_dict():
            raise CheckpointCorrupt("coverage plan does not match checkpoint plan")
        source_hash = str(data.get("source_hash", ""))
        settings_hash = str(data.get("settings_hash", ""))
        if source_hash != canonical_hash(identity):
            raise CheckpointCorrupt("checkpoint source hash does not match source identity")
        if settings_hash != canonical_hash(settings):
            raise CheckpointCorrupt("checkpoint settings hash does not match settings")
        params = data.get("parameters", {})
        expected_params = {
            "duration": plan.duration,
            "chunk_size": plan.chunk_size,
            "overlap": plan.overlap,
            "plan_id": plan.plan_id,
        }
        for key, expected in expected_params.items():
            if key not in params:
                raise CheckpointCorrupt(f"checkpoint is missing parameter {key}")
            if key == "plan_id":
                if str(params[key]) != expected:
                    raise CheckpointCorrupt("checkpoint plan_id does not match plan")
            elif finite_decimal(params[key], key) != finite_decimal(expected, key):
                raise CheckpointCorrupt(f"checkpoint parameter {key} does not match plan")
        engine_version = str(data.get("engine_version", ENGINE_VERSION))
        if str(params.get("engine_version", engine_version)) != engine_version:
            raise CheckpointCorrupt("checkpoint engine version does not match payload")
        if str(params.get("settings_hash", settings_hash)) != settings_hash:
            raise CheckpointCorrupt("checkpoint settings hash does not match parameters")
        return cls(
            source_identity=identity,
            source_hash=source_hash,
            settings=settings,
            settings_hash=settings_hash,
            plan=plan,
            coverage=coverage,
            engine_version=engine_version,
        )


def _envelope(session: TimelineSession) -> dict[str, Any]:
    payload = session.to_dict()
    return {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "payload": payload,
        "payload_hash": canonical_hash(payload),
    }


def checkpoint_exists(path: Any) -> bool:
    return Path(path).is_file()


def save_checkpoint(
    path: Any,
    session: TimelineSession,
    allow_replace: bool = False,
    replace_corrupt: bool = False,
) -> Path:
    """Atomically write a checkpoint; refuse to overwrite unrelated valid state."""
    target = Path(path)
    if target.suffix.lower() != ".json":
        raise CheckpointError("checkpoint path must end in .json")
    if target.exists():
        if not allow_replace:
            raise CheckpointError("checkpoint already exists; explicitly allow replacement")
        try:
            existing = load_checkpoint(target).session
        except CheckpointCorrupt as exc:
            if not replace_corrupt:
                raise CheckpointError(f"refusing to overwrite corrupt checkpoint: {exc}") from exc
        else:
            if existing.source_hash != session.source_hash:
                raise SourceMismatch("refusing to overwrite a checkpoint for a different source")
            if existing.plan.plan_id != session.plan.plan_id:
                raise ParameterMismatch("refusing to overwrite a checkpoint for different plan parameters")
            if existing.engine_version != session.engine_version:
                raise ParameterMismatch("refusing to overwrite a checkpoint from another engine version")

    document = _envelope(session)
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.parent / f".{target.name}.tmp.{uuid.uuid4().hex}"
    try:
        with open(temp, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def checkpoint_delta_path(path: Any, chunk_id: Any) -> Path:
    """Return the atomic per-chunk coverage delta beside a checkpoint."""
    target = Path(path)
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(chunk_id))
    if not safe:
        raise CheckpointError("chunk_id must not be empty")
    return target.with_name(f"{target.stem}.coverage.{safe}.json")


def save_checkpoint_delta(
    path: Any,
    session: TimelineSession,
    chunk_id: str,
    base_hash: str,
    *,
    allow_replace: bool = True,
) -> Path:
    """Persist one verified chunk state without rewriting the whole checkpoint."""
    target = checkpoint_delta_path(path, chunk_id)
    if chunk_id not in session.coverage.chunks:
        raise CheckpointError(f"unknown chunk_id: {chunk_id}")
    if target.exists() and not allow_replace:
        raise CheckpointError("checkpoint delta already exists; explicitly allow replacement")
    body = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "source_hash": session.source_hash,
        "settings_hash": session.settings_hash,
        "plan_id": session.plan.plan_id,
        "engine_version": session.engine_version,
        "base_hash": str(base_hash),
        "chunk_id": str(chunk_id),
        "state": session.coverage.chunks[chunk_id].to_dict(),
    }
    document = {
        "schema_version": CHECKPOINT_SCHEMA_VERSION,
        "body": body,
        "body_hash": canonical_hash(body),
    }
    text = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.parent / f".{target.name}.tmp.{uuid.uuid4().hex}"
    try:
        with open(temp, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except Exception:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def clear_checkpoint_deltas(path: Any) -> int:
    """Remove per-chunk deltas after a full checkpoint has been normalized."""
    target = Path(path)
    removed = 0
    patterns = (f"{target.stem}.coverage.*.json", f".{target.stem}.coverage.*.tmp.*")
    for pattern in patterns:
        for item in target.parent.glob(pattern):
            try:
                item.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def load_checkpoint(
    path: Any,
    expected_source: Mapping[str, Any] | None = None,
    expected_settings: Mapping[str, Any] | None = None,
    expected_plan: TimelinePlan | None = None,
    expected_engine_version: str | None = None,
) -> CheckpointResult:
    """Load and validate a checkpoint; return honest warnings for stale temp files."""
    target = Path(path)
    if not target.is_file():
        raise CheckpointMissing(f"checkpoint not found: {target}")
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckpointCorrupt(f"checkpoint is unreadable or invalid JSON: {exc}") from exc
    if not isinstance(document, dict) or int(document.get("schema_version", -1)) != CHECKPOINT_SCHEMA_VERSION:
        raise CheckpointCorrupt("unsupported checkpoint schema version")
    payload = document.get("payload")
    if not isinstance(payload, dict):
        raise CheckpointCorrupt("checkpoint payload is missing")
    payload_digest = canonical_hash(payload)
    if str(document.get("payload_hash", "")) != payload_digest:
        raise CheckpointCorrupt("checkpoint payload hash mismatch")
    try:
        session = TimelineSession.from_dict(payload)
    except CheckpointError:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckpointCorrupt(f"checkpoint payload is invalid: {exc}") from exc

    if expected_source is not None and canonical_hash(dict(expected_source)) != session.source_hash:
        raise SourceMismatch("checkpoint belongs to a different source")
    if expected_settings is not None and canonical_hash(dict(expected_settings)) != session.settings_hash:
        raise ParameterMismatch("checkpoint belongs to different settings")
    if expected_plan is not None and expected_plan.to_dict() != session.plan.to_dict():
        raise ParameterMismatch("checkpoint belongs to a different timeline plan")
    if expected_engine_version is not None and str(expected_engine_version) != session.engine_version:
        raise ParameterMismatch("checkpoint belongs to a different engine version")

    try:
        deltas = sorted(target.parent.glob(f"{target.stem}.coverage.*.json"))
    except OSError:
        deltas = []
    for item in deltas:
        try:
            delta_document = json.loads(item.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CheckpointCorrupt(f"checkpoint delta is unreadable: {exc}") from exc
        if not isinstance(delta_document, dict) or int(delta_document.get("schema_version", -1)) != CHECKPOINT_SCHEMA_VERSION:
            raise CheckpointCorrupt("checkpoint delta has an unsupported schema")
        body = delta_document.get("body")
        if not isinstance(body, dict):
            raise CheckpointCorrupt("checkpoint delta body is missing")
        if str(delta_document.get("body_hash", "")) != canonical_hash(body):
            raise CheckpointCorrupt("checkpoint delta hash mismatch")
        if str(body.get("base_hash", "")) != payload_digest:
            continue  # normalized full checkpoint supersedes older deltas
        if (
            str(body.get("source_hash", "")) != session.source_hash
            or str(body.get("settings_hash", "")) != session.settings_hash
            or str(body.get("plan_id", "")) != session.plan.plan_id
            or str(body.get("engine_version", "")) != session.engine_version
        ):
            raise CheckpointCorrupt("checkpoint delta belongs to a different session")
        chunk_id = str(body.get("chunk_id", ""))
        if chunk_id not in session.coverage.chunks:
            raise CheckpointCorrupt("checkpoint delta refers to an unknown chunk")
        state_data = body.get("state")
        if not isinstance(state_data, dict) or str(state_data.get("chunk_id", "")) != chunk_id:
            raise CheckpointCorrupt("checkpoint delta chunk state is malformed")
        try:
            state = ChunkState.from_dict(state_data)
        except (KeyError, TypeError, ValueError) as exc:
            raise CheckpointCorrupt(f"checkpoint delta chunk state is invalid: {exc}") from exc
        planned = session.coverage.chunks[chunk_id]
        if (
            state.index != planned.index
            or state.start != planned.start
            or state.end != planned.end
            or state.core_start != planned.core_start
            or state.core_end != planned.core_end
        ):
            raise CheckpointCorrupt("checkpoint delta chunk boundaries do not match plan")
        session.coverage.chunks[chunk_id] = state

    warnings: list[str] = []
    try:
        stale = sorted(target.parent.glob(f".{target.name}.tmp.*"))
        stale.extend(sorted(target.parent.glob(f".{target.stem}.coverage.*.tmp.*")))
    except OSError:
        stale = []
    for item in stale:
        warnings.append(f"interrupted checkpoint write left temporary file: {item.name}")
    return CheckpointResult(session=session, warnings=warnings, payload_hash=payload_digest)


def resume_session(
    path: Any,
    source_identity: Mapping[str, Any],
    duration: Any,
    chunk_size: Any = DEFAULT_CHUNK_SECONDS,
    overlap: Any = DEFAULT_OVERLAP_SECONDS,
    settings: Mapping[str, Any] | None = None,
    engine_version: str = ENGINE_VERSION,
) -> CheckpointResult:
    """Resume only from a checkpoint matching source, plan, settings and engine."""
    expected_plan = plan_timeline(duration, chunk_size, overlap)
    return load_checkpoint(
        path,
        expected_source=source_identity,
        expected_settings=settings or {},
        expected_plan=expected_plan,
        expected_engine_version=engine_version,
    )


def resume_or_create(
    path: Any,
    source_identity: Mapping[str, Any],
    duration: Any,
    chunk_size: Any = DEFAULT_CHUNK_SECONDS,
    overlap: Any = DEFAULT_OVERLAP_SECONDS,
    settings: Mapping[str, Any] | None = None,
    engine_version: str = ENGINE_VERSION,
) -> CheckpointResult:
    """Return an existing validated session or a fresh one when none exists."""
    if checkpoint_exists(path):
        return resume_session(
            path,
            source_identity,
            duration,
            chunk_size,
            overlap,
            settings,
            engine_version,
        )
    session = TimelineSession.create(
        source_identity,
        duration,
        chunk_size,
        overlap,
        settings,
        engine_version,
    )
    return CheckpointResult(session=session, warnings=["checkpoint missing; created fresh session"])
