"""Phase 8 isolated final post-clip integration orchestrator.

This module coordinates already-validated Phase 1-7 decisions. It never creates
new visual decisions, never modifies the source clip, and never connects to the
application UI, API, jobs, export or re-edit flows. It dispatches to existing
renderers only; it does not duplicate their analysis or effects.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

import action_effects
import audio_visual_integration as audio_visual
import cinematic_grade
import cinematic_transition
import dynamic_motion
import encoders
import media_probe
import postclip_engine as engine
import professional_finishing

INTEGRATION_VERSION = 1
INTEGRATION_KEY = "postclip_final_integration"

FULL_UNIFIED = "unified_full_clip"
TRANSITION_STAGE = "transition_proof_stage"
EFFECTS_STAGE = "effects_proof_stage"
NOOP = "no_effect_passthrough"
REJECTED = "rejected_unsupported_combination"
MODES = frozenset({FULL_UNIFIED, TRANSITION_STAGE, EFFECTS_STAGE, NOOP, REJECTED})
RENDER_MODES = frozenset({FULL_UNIFIED, TRANSITION_STAGE, EFFECTS_STAGE, NOOP})

OPERATIONS = frozenset({
    "grading", "motion", "transitions", "effects", "finishing", "audio",
    "subtitles", "facecam", "gameplay",
})
FULL_FAMILY = ("audio", "grading", "motion", "finishing")
PROOF_FAMILY = ("transitions", "effects")
_PHASE_LABELS = {
    "grading": "phase2", "motion": "phase3", "transitions": "phase4",
    "effects": "phase5", "finishing": "phase6", "audio": "phase7",
}


class IntegrationError(Exception):
    """Phase 8 orchestration failed safely."""


class ExecutionError(IntegrationError):
    """A Phase 8 render was refused or failed."""


@dataclass(frozen=True)
class ExecutionStage:
    """One bounded rendering stage, always backed by an existing Phase 1-7 renderer."""

    id: str
    order: int
    phase: str
    operation: str
    action: str
    renderer: str
    reason: str
    parameters: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["parameters"] = dict(self.parameters)
        return data

    @classmethod
    def from_mapping(cls, value: Any) -> "ExecutionStage":
        data = _mapping(value, "execution_stage")
        return cls(
            id=_text(data["id"], "execution_stage.id", 1, 80),
            order=int(_number(data["order"], "execution_stage.order", 0, 64, integer=True)),
            phase=_text(data["phase"], "execution_stage.phase", 1, 40),
            operation=_text(data["operation"], "execution_stage.operation", 1, 40),
            action=_text(data["action"], "execution_stage.action", 1, 40),
            renderer=_text(data["renderer"], "execution_stage.renderer", 1, 120),
            reason=_text(data.get("reason", ""), "execution_stage.reason", 0, 400),
            parameters=dict(_mapping(data.get("parameters", {}), "execution_stage.parameters")),
        )


@dataclass(frozen=True)
class ExecutionPlan:
    """Traceable, inspectable Phase 8 render plan built only from attached decisions."""

    version: int
    plan_digest: str
    mode: str
    stages: tuple[ExecutionStage, ...]
    combined_operations: tuple[str, ...]
    separate_operations: tuple[str, ...]
    skipped_operations: tuple[str, ...]
    enabled_phases: tuple[str, ...]
    reasons: tuple[str, ...]
    encoding_passes: int
    intermediate_files: int
    audit: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "integration_key": INTEGRATION_KEY,
            "plan_digest": self.plan_digest,
            "mode": self.mode,
            "stages": [stage.to_dict() for stage in self.stages],
            "combined_operations": list(self.combined_operations),
            "separate_operations": list(self.separate_operations),
            "skipped_operations": list(self.skipped_operations),
            "enabled_phases": list(self.enabled_phases),
            "reasons": list(self.reasons),
            "encoding_passes": self.encoding_passes,
            "intermediate_files": self.intermediate_files,
            "audit": json.loads(json.dumps(self.audit, ensure_ascii=False, sort_keys=True)),
        }

    @classmethod
    def from_mapping(cls, value: Any) -> "ExecutionPlan":
        data = _mapping(value, "execution_plan")
        return cls(
            version=int(_number(data["version"], "execution_plan.version", 1, 1, integer=True)),
            plan_digest=_text(data["plan_digest"], "execution_plan.plan_digest", 1, 128),
            mode=_choice(data["mode"], MODES, "execution_plan.mode"),
            stages=tuple(
                ExecutionStage.from_mapping(item)
                for item in _items(data.get("stages", ()), "execution_plan.stages")
            ),
            combined_operations=tuple(_operation(item) for item in _items(data.get("combined_operations", ()), "execution_plan.combined_operations")),
            separate_operations=tuple(_operation(item) for item in _items(data.get("separate_operations", ()), "execution_plan.separate_operations")),
            skipped_operations=tuple(_operation(item) for item in _items(data.get("skipped_operations", ()), "execution_plan.skipped_operations")),
            enabled_phases=tuple(_text(item, "execution_plan.phase", 1, 40) for item in _items(data.get("enabled_phases", ()), "execution_plan.enabled_phases")),
            reasons=tuple(_text(item, "execution_plan.reason", 0, 400) for item in _items(data.get("reasons", ()), "execution_plan.reasons")),
            encoding_passes=int(_number(data["encoding_passes"], "execution_plan.encoding_passes", 0, 64, integer=True)),
            intermediate_files=int(_number(data["intermediate_files"], "execution_plan.intermediate_files", 0, 64, integer=True)),
            audit=dict(_mapping(data.get("audit", {}), "execution_plan.audit")),
        )


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ExecutionError(f"{label} must be a mapping")
    return value


def _items(value: Any, label: str) -> Sequence[Any]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ExecutionError(f"{label} must be a sequence")
    return value


def _text(value: Any, label: str, minimum: int, maximum: int) -> str:
    if not isinstance(value, str):
        raise ExecutionError(f"{label} must be text")
    if len(value) < minimum or len(value) > maximum:
        raise ExecutionError(f"{label} has an invalid length")
    return value


def _number(value: Any, label: str, minimum: float, maximum: float,
            integer: bool = False) -> float | int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExecutionError(f"{label} must be a number")
    if not (minimum <= float(value) <= maximum):
        raise ExecutionError(f"{label} is outside its safe range")
    if integer and float(value) != int(value):
        raise ExecutionError(f"{label} must be an integer")
    return int(value) if integer else float(value)


def _choice(value: Any, choices: frozenset[str] | tuple[str, ...] | set[str], label: str) -> str:
    text = _text(value, label, 1, 80)
    if text not in choices:
        raise ExecutionError(f"{label} has an unsupported value")
    return text


def _operation(value: Any) -> str:
    return _choice(value, OPERATIONS, "execution_plan.operation")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_decision(plan: engine.EditPlan, module: Any, validator: Callable[[Any], tuple[str, ...]],
                   key: str) -> Any | None:
    try:
        decision = module.decision_from_plan(plan)
    except module.DecisionError as exc:
        raise IntegrationError(f"invalid {key} metadata on plan: {exc}") from exc
    if decision is None:
        return None
    issues = validator(decision)
    if issues:
        raise IntegrationError(f"invalid {key} decision: " + "; ".join(issues))
    return decision


def _active(decision: Any) -> bool:
    return bool(
        decision is not None
        and getattr(decision, "enabled", False)
        and not getattr(decision, "rejected", False)
    )


def collect_decisions(plan: engine.EditPlan) -> dict[str, Any]:
    """Read and validate already-attached Phase 2-7 decisions without creating any."""
    if not isinstance(plan, engine.EditPlan):
        raise IntegrationError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan, verify_source=True)
    return {
        "grading": _read_decision(plan, cinematic_grade, cinematic_grade.validate_grading_decision, "grading"),
        "motion": _read_decision(plan, dynamic_motion, dynamic_motion.validate_motion_decision, "motion"),
        "transitions": _read_decision(plan, cinematic_transition, cinematic_transition.validate_transition_decision, "transitions"),
        "effects": _read_decision(plan, action_effects, action_effects.validate_effect_decision, "effects"),
        "finishing": _read_decision(plan, professional_finishing, professional_finishing.validate_finishing_decision, "finishing"),
        "audio": _read_decision(plan, audio_visual, audio_visual.validate_integration_decision, "audio aware"),
    }


def _statuses(decisions: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: {
            "present": decision is not None,
            "enabled": _active(decision),
            "rejected": bool(getattr(decision, "rejected", False)) if decision is not None else False,
            "id": str(getattr(decision, "id", "")) if decision is not None else "",
        }
        for key, decision in decisions.items()
    }


def _unique(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


def build_execution_plan(plan: engine.EditPlan) -> ExecutionPlan:
    """Build a bounded Phase 8 plan. This function never runs FFmpeg."""
    decisions = collect_decisions(plan)
    statuses = _statuses(decisions)
    active = {key: bool(value["enabled"]) for key, value in statuses.items()}
    reasons: list[str] = []
    skipped: list[str] = []
    reject_reasons: list[str] = []

    for key in FULL_FAMILY + PROOF_FAMILY:
        status = statuses[key]
        if not status["enabled"]:
            if status["rejected"]:
                skipped.append(key)
                reasons.append(f"{key} decision was rejected and will not render")
            elif status["present"]:
                skipped.append(key)
                reasons.append(f"{key} decision is disabled and will not render")
            else:
                reasons.append(f"no {key} decision is attached")

    if active["transitions"] and active["effects"]:
        reject_reasons.append("Phase 4 transitions and Phase 5 effects require different proof windows")
    if active["transitions"] and (active["finishing"] or active["audio"]):
        reject_reasons.append("Phase 4 transition proof windows cannot be combined with full-clip finishing or audio-aware rendering")
    if active["effects"] and (active["finishing"] or active["audio"]):
        reject_reasons.append("Phase 5 effects proof windows cannot be combined with full-clip finishing or audio-aware rendering")
    enabled_speed = tuple(
        ramp for ramp in plan.decisions.speed
        if ramp.enabled and abs(ramp.factor - 1.0) > 1e-6
    )
    if enabled_speed:
        reject_reasons.append("enabled speed ramps are rejected by Phase 1 validation")

    gate: dict[str, bool] = {}
    if active["audio"]:
        gate = decisions["audio"].render_gate()
        for key in ("grading", "motion", "finishing", "transitions", "effects"):
            if active[key] and not gate.get(key, False):
                if key in PROOF_FAMILY:
                    reject_reasons.append(f"audio-aware gate disabled {key}")
                else:
                    skipped.append(key)
                    reasons.append(f"audio-aware gate disabled {key}")
        reasons.append("audio-aware decisions are applied only through the existing Phase 7 renderer")

    if reject_reasons:
        stages = (ExecutionStage(
            id="stage-001-rejected", order=1, phase="8", operation="audio" if active["audio"] else "grading",
            action="reject", renderer="none", reason="unsupported combination; no FFmpeg was run",
            parameters={"reasons": list(reject_reasons)},
        ),)
        return ExecutionPlan(
            version=INTEGRATION_VERSION, plan_digest=engine.plan_digest(plan), mode=REJECTED,
            stages=stages, combined_operations=(), separate_operations=(),
            skipped_operations=_unique(skipped), enabled_phases=_unique(
                phase for key, phase in _PHASE_LABELS.items() if active[key]
            ),
            reasons=_unique(tuple(reject_reasons + reasons)), encoding_passes=0,
            intermediate_files=0, audit=statuses,
        )

    if active["transitions"]:
        mode = TRANSITION_STAGE
        renderer = "cinematic_transition.render_transition"
        operations = ("grading", "motion", "transitions")
        stage_parameters = {
            "include_grading": active["grading"],
            "include_motion": active["motion"],
        }
        reasons.append("transition proof window executed in one bounded graph; no full-clip finishing stage was added")
    elif active["effects"]:
        mode = EFFECTS_STAGE
        renderer = "action_effects.render_effects"
        operations = ("grading", "motion", "effects")
        stage_parameters = {
            "include_grading": active["grading"],
            "include_motion": active["motion"],
        }
        reasons.append("effects proof window executed in one bounded graph; no full-clip finishing stage was added")
    elif active["audio"] or any(active[key] for key in FULL_FAMILY):
        mode = FULL_UNIFIED
        renderer = "audio_visual_integration.render_integration" if active["audio"] else _full_family_renderer(active, gate)
        operations = tuple(
            key for key in FULL_FAMILY
            if active[key] and (key == "audio" or not gate or gate.get(key, False))
        )
        stage_parameters = {
            "audio_profile": str(decisions["audio"].profile) if active["audio"] else "off",
            "gate": dict(gate),
        }
        reasons.append("compatible full-clip operations share one final encoding pass")
    else:
        mode = NOOP
        renderer = "postclip_final_integration.render_noop"
        operations = ()
        stage_parameters = {}
        reasons.append("no enabled post-clip decision; one validated pass-through render preserves the timeline")

    stage_action = "unified" if mode in {FULL_UNIFIED, NOOP} else "separate"
    stage = ExecutionStage(
        id="stage-001-render", order=1, phase="8",
        operation=operations[-1] if operations else "grading",
        action=stage_action, renderer=renderer,
        reason="; ".join(reasons[-2:]) or "single bounded render stage",
        parameters=stage_parameters,
    )
    return ExecutionPlan(
        version=INTEGRATION_VERSION, plan_digest=engine.plan_digest(plan), mode=mode,
        stages=(stage,), combined_operations=operations,
        separate_operations=tuple(key for key in PROOF_FAMILY if active[key]),
        skipped_operations=_unique(skipped),
        enabled_phases=_unique(
            phase for key, phase in _PHASE_LABELS.items() if active[key]
        ),
        reasons=_unique(tuple(reasons)), encoding_passes=1, intermediate_files=0,
        audit=statuses,
    )


def _full_family_renderer(active: Mapping[str, bool], gate: Mapping[str, bool]) -> str:
    if active["finishing"]:
        return "professional_finishing.render_finishing"
    if active["motion"] and (not gate or gate.get("motion", False)):
        return "dynamic_motion.render_motion"
    if active["grading"] and (not gate or gate.get("grading", False)):
        return "cinematic_grade.render_grade"
    return "postclip_final_integration.render_noop"


def validate_execution_plan(execution_plan: ExecutionPlan) -> tuple[str, ...]:
    """Return all issues; an empty tuple means the plan is safe to execute."""
    if not isinstance(execution_plan, ExecutionPlan):
        return ("execution_plan must be an ExecutionPlan",)
    issues: list[str] = []
    if execution_plan.version != INTEGRATION_VERSION:
        issues.append("unsupported execution plan version")
    if not execution_plan.plan_digest:
        issues.append("missing plan digest")
    if execution_plan.mode not in MODES:
        issues.append("unsupported execution mode")
    ids = [stage.id for stage in execution_plan.stages]
    if len(ids) != len(set(ids)):
        issues.append("duplicate stage ids")
    actionable = [stage for stage in execution_plan.stages if stage.action in {"unified", "separate"}]
    if execution_plan.mode in RENDER_MODES and len(actionable) != 1:
        issues.append("render modes require exactly one actionable stage")
    if execution_plan.mode == REJECTED and actionable:
        issues.append("a rejected plan cannot have an actionable stage")
    if execution_plan.mode in RENDER_MODES and execution_plan.encoding_passes != 1:
        issues.append("render modes require exactly one final encoding pass")
    if execution_plan.mode == REJECTED and execution_plan.encoding_passes != 0:
        issues.append("a rejected plan cannot declare an encoding pass")
    if execution_plan.intermediate_files != 0:
        issues.append("Phase 8 must not create intermediate files")
    for key in ("combined_operations", "separate_operations", "skipped_operations"):
        values = tuple(getattr(execution_plan, key))
        if len(values) != len(set(values)):
            issues.append(f"duplicate operations in {key}")
        if any(value not in OPERATIONS for value in values):
            issues.append(f"unknown operation in {key}")
    return tuple(issues)


def _probe_checks(source: media_probe.MediaInfo, output: media_probe.MediaInfo) -> list[str]:
    issues: list[str] = []
    if not output.has_video:
        issues.append("output has no video stream")
        return issues
    if output.video_width != source.video_width or output.video_height != source.video_height:
        issues.append("output resolution changed")
    if source.video_frame_rate > 0 and abs(output.video_frame_rate - source.video_frame_rate) > 0.25:
        issues.append("output frame rate changed")
    if abs(output.duration - source.duration) > max(0.15, source.duration * 0.03):
        issues.append("output duration changed")
    if output.has_audio != source.has_audio:
        issues.append("audio presence changed")
    return issues


def render_noop(
    plan: engine.EditPlan,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
) -> dict[str, Any]:
    """Validate and produce one unchanged pass-through render on B: only."""
    if not isinstance(plan, engine.EditPlan):
        raise ExecutionError("plan must be a Phase 1 EditPlan")
    engine.require_valid_plan(plan, verify_source=True)
    intent = engine.prepare_render(plan, name=output_name, data_root=data_root,
                                   allow_overwrite=allow_overwrite)
    source_path = Path(intent.source_path)
    final_path = Path(intent.output_path)
    source_info = media_probe.probe_media(source_path, timeout=timeout)
    if not source_info.has_video or source_info.video_width <= 0 or source_info.video_height <= 0:
        raise ExecutionError("source video stream is unusable")
    if (source_info.video_width, source_info.video_height) != (plan.render.width, plan.render.height):
        raise ExecutionError("no-effect render requires plan dimensions to match the source")
    temporary = engine.resolve_output_path(
        source_path,
        f".{final_path.stem}.{uuid.uuid4().hex}.partial.mp4",
        data_root=data_root,
        create_parent=True,
    )
    started = time.perf_counter()
    last_error = "no encoder attempt completed"
    published = False
    encoder_used = "unknown"
    audio_mode = "none"
    try:
        for encoder_args in encoders.h264(cq=plan.render.crf, x264_preset=plan.render.preset):
            audio_modes = (
                [["-c:a", "copy"], ["-c:a", "aac", "-b:a", "128k"]]
                if source_info.has_audio else [[]]
            )
            for audio_args in audio_modes:
                command = [
                    "ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-y",
                    "-i", str(source_path), "-map", "0:v:0",
                ]
                if source_info.has_audio:
                    command += ["-map", "0:a:0"]
                command += [
                    *audio_args, *encoder_args,
                    "-pix_fmt", plan.render.pixel_format,
                    "-threads", str(max(1, min(4, int(plan.processing.threads or 2)))),
                    "-movflags", "+faststart", str(temporary),
                ]
                try:
                    result = subprocess.run(
                        command, capture_output=True, text=True, timeout=timeout,
                        stdin=subprocess.DEVNULL,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    last_error = str(exc)
                    continue
                if result.returncode != 0:
                    last_error = (result.stderr or "ffmpeg failed").strip()[-2000:]
                    if temporary.exists():
                        temporary.unlink()
                    continue
                if not temporary.is_file() or temporary.stat().st_size <= 0:
                    last_error = "ffmpeg produced no output file"
                    continue
                audio_mode = "copy" if audio_args and audio_args[1] == "copy" else ("aac" if audio_args else "none")
                encoder_used = encoder_args[1] if len(encoder_args) > 1 else "unknown"
                published = True
                break
            if published:
                break
        if not published:
            raise ExecutionError(last_error)
        output_info = media_probe.probe_media(temporary, timeout=timeout)
        probe_issues = _probe_checks(source_info, output_info)
        if probe_issues:
            raise ExecutionError("output validation failed: " + "; ".join(probe_issues))
        decode = subprocess.run(
            ["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(temporary),
             "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        )
        if decode.returncode != 0:
            raise ExecutionError("output failed full decode validation: " + (decode.stderr or "").strip()[-1000:])
        source_hash = _sha256(source_path)
        if plan.source.sha256 and source_hash != plan.source.sha256:
            raise ExecutionError("source hash changed before publish")
        temporary.replace(final_path)
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise
    return {
        "output_path": str(final_path),
        "source_path": str(source_path),
        "source_sha256": _sha256(source_path),
        "encoder": encoder_used,
        "audio_mode": audio_mode,
        "filter_chain": "none",
        "source_duration": source_info.duration,
        "output_duration": output_info.duration,
        "source_resolution": [source_info.video_width, source_info.video_height],
        "output_resolution": [output_info.video_width, output_info.video_height],
        "source_fps": source_info.video_frame_rate,
        "output_fps": output_info.video_frame_rate,
        "probe_checks": [],
        "full_decode_ok": True,
        "elapsed_seconds": _round(time.perf_counter() - started),
        "partial_artifacts": [
            str(path) for path in final_path.parent.glob(f".{final_path.stem}.*.partial.mp4")
        ],
    }


def _round(value: float) -> float:
    return round(float(value), 4)


def execute(
    plan: engine.EditPlan,
    execution_plan: ExecutionPlan | None = None,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
    timeout: float = 240.0,
    cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute one safe Phase 8 stage and return validated renderer evidence."""
    if not isinstance(plan, engine.EditPlan):
        raise ExecutionError("plan must be a Phase 1 EditPlan")
    resolved = execution_plan if execution_plan is not None else build_execution_plan(plan)
    issues = validate_execution_plan(resolved)
    if issues:
        raise ExecutionError("invalid execution plan: " + "; ".join(issues))
    if cancel is not None and bool(cancel()):
        raise ExecutionError("cancelled before render; no FFmpeg was run")
    if resolved.mode == REJECTED:
        raise ExecutionError("; ".join(resolved.reasons))

    decisions = collect_decisions(plan)
    active = {key: _active(value) for key, value in decisions.items()}
    gate = decisions["audio"].render_gate() if active["audio"] else {}
    renderer = resolved.stages[0].renderer
    name = output_name or f"{plan.id}_phase8_{uuid.uuid4().hex[:8]}"
    started = time.perf_counter()

    if renderer == "postclip_final_integration.render_noop":
        result = render_noop(plan, name, data_root, allow_overwrite, timeout)
    elif renderer == "audio_visual_integration.render_integration":
        result = audio_visual.render_integration(plan, output_name=name, data_root=data_root,
                                                 allow_overwrite=allow_overwrite, timeout=timeout)
    elif renderer == "professional_finishing.render_finishing":
        result = professional_finishing.render_finishing(
            plan, output_name=name, data_root=data_root, allow_overwrite=allow_overwrite,
            timeout=timeout,
            include_grading=active["grading"] and gate.get("grading", True),
            include_motion=active["motion"] and gate.get("motion", True),
        )
    elif renderer == "dynamic_motion.render_motion":
        result = dynamic_motion.render_motion(
            plan, output_name=name, data_root=data_root, allow_overwrite=allow_overwrite,
            timeout=timeout, include_grading=active["grading"],
        )
    elif renderer == "cinematic_grade.render_grade":
        result = cinematic_grade.render_grade(plan, output_name=name, data_root=data_root,
                                              allow_overwrite=allow_overwrite, timeout=timeout)
    elif renderer == "cinematic_transition.render_transition":
        result = cinematic_transition.render_transition(
            plan, output_name=name, data_root=data_root, allow_overwrite=allow_overwrite,
            timeout=timeout, include_grading=active["grading"], include_motion=active["motion"],
        )
    elif renderer == "action_effects.render_effects":
        result = action_effects.render_effects(
            plan, output_name=name, data_root=data_root, allow_overwrite=allow_overwrite,
            timeout=timeout, include_grading=active["grading"], include_motion=active["motion"],
        )
    else:
        raise ExecutionError(f"unsupported Phase 8 renderer: {renderer}")

    payload = dict(result)
    output_value = payload.get("output_path") or payload.get("output")
    if not output_value or not Path(output_value).is_file():
        raise ExecutionError("renderer did not publish a verified output")
    output_path = Path(output_value)
    partials = list(output_path.parent.glob(f".{output_path.stem}.*.partial.mp4"))
    if partials:
        raise ExecutionError("partial artifacts remained after render: " + ", ".join(map(str, partials[:4])))
    payload["phase8"] = {
        "version": INTEGRATION_VERSION,
        "integration_key": INTEGRATION_KEY,
        "execution_plan": resolved.to_dict(),
        "renderer": renderer,
        "encoding_passes": resolved.encoding_passes,
        "intermediate_files": resolved.intermediate_files,
        "total_elapsed_seconds": _round(time.perf_counter() - started),
        "partial_artifacts": [],
    }
    return payload


def prepare_render(
    plan: engine.EditPlan,
    output_name: str | None = None,
    data_root: Any | None = None,
    allow_overwrite: bool = False,
) -> dict[str, Any]:
    """Validate the plan, build the execution plan and resolve a safe output without FFmpeg."""
    execution_plan = build_execution_plan(plan)
    issues = validate_execution_plan(execution_plan)
    if issues:
        raise ExecutionError("invalid execution plan: " + "; ".join(issues))
    if execution_plan.mode == REJECTED:
        raise ExecutionError("; ".join(execution_plan.reasons))
    if not isinstance(plan, engine.EditPlan):
        raise ExecutionError("plan must be a Phase 1 EditPlan")
    intent = engine.prepare_render(
        plan, name=output_name or f"{plan.id}_phase8", data_root=data_root,
        allow_overwrite=allow_overwrite,
    )
    return {
        "output_name": output_name or f"{plan.id}_phase8",
        "plan_digest": intent.plan_digest,
        "source_path": intent.source_path,
        "output_path": intent.output_path,
        "output_root": intent.output_root,
        "execution_plan": execution_plan.to_dict(),
        "effects_enabled": bool(execution_plan.combined_operations),
    }


__all__ = [
    "INTEGRATION_VERSION", "INTEGRATION_KEY", "FULL_UNIFIED", "TRANSITION_STAGE",
    "EFFECTS_STAGE", "NOOP", "REJECTED", "MODES", "RENDER_MODES", "OPERATIONS",
    "IntegrationError", "ExecutionError", "ExecutionStage", "ExecutionPlan",
    "collect_decisions", "build_execution_plan", "validate_execution_plan",
    "render_noop", "execute", "prepare_render",
]
