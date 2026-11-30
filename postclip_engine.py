"""Isolated foundation for a future cinematic post-clip editing engine.

Phase 1 is deliberately non-rendering: this module defines and validates an edit plan,
protects the source clip, and prepares a render boundary for a future renderer. It does
not build FFmpeg filters, apply visual effects, register API routes, or alter exports.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Mapping

import media_probe
import storage

ENGINE_VERSION = "0.1.0"
PLAN_VERSION = 1
VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"})
MAX_PLAN_BYTES = 4 * 1024 * 1024
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


class PostClipError(Exception):
    """Base class for safe, explicit foundation failures."""


class PlanError(PostClipError, ValueError):
    """Raised when an edit plan is malformed, unsupported or unsafe."""


class SourceError(PlanError):
    """Raised when a source clip is missing, unusable or changed."""


class OutputSafetyError(PlanError):
    """Raised when an output path could escape the engine root or touch a source."""


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise PlanError(f"{label} must be an object")
    return dict(value)


def _keys(data: dict[str, Any], allowed: set[str], label: str, required: tuple[str, ...] = ()) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise PlanError(f"{label} has unsupported fields: {', '.join(extra)}")
    missing = [key for key in required if key not in data]
    if missing:
        raise PlanError(f"{label} is missing: {', '.join(missing)}")


def _text(value: Any, label: str, minimum: int = 0, maximum: int = 200,
          pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str):
        raise PlanError(f"{label} must be text")
    value = value.strip()
    if not minimum <= len(value) <= maximum:
        raise PlanError(f"{label} must be {minimum}-{maximum} characters")
    if pattern and not pattern.fullmatch(value):
        raise PlanError(f"{label} has an invalid format")
    return value


def _number(value: Any, label: str, low: float | None = None, high: float | None = None,
            integer: bool = False) -> float | int:
    if isinstance(value, bool):
        raise PlanError(f"{label} must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PlanError(f"{label} must be a number") from exc
    if not math.isfinite(number):
        raise PlanError(f"{label} must be finite")
    if low is not None and number < low:
        raise PlanError(f"{label} is below its allowed minimum")
    if high is not None and number > high:
        raise PlanError(f"{label} is above its allowed maximum")
    if integer:
        if number != int(number):
            raise PlanError(f"{label} must be a whole number")
        return int(number)
    return number


def _positive(value: Any, label: str) -> float:
    number = float(_number(value, label, low=0.0))
    if number <= 0:
        raise PlanError(f"{label} must be greater than zero")
    return number


def _boolean(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise PlanError(f"{label} must be true or false")
    return value

def _interval(start: Any, end: Any, label: str) -> tuple[float, float]:
    start_value = float(_number(start, f"{label}.start", 0))
    end_value = _positive(end, f"{label}.end")
    if end_value <= start_value:
        raise PlanError(f"{label}.end must be after start")
    return start_value, end_value


def _choice(value: Any, choices: frozenset[str] | tuple[str, ...], label: str) -> str:
    text = _text(value, label, 1, 80)
    if text not in choices:
        raise PlanError(f"{label} is not supported: {text}")
    return text


def _items(value: Any, label: str) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise PlanError(f"{label} must be a list")
    return list(value)


def _json_safe(value: Any, label: str, depth: int = 0) -> Any:
    """Only plain JSON data is allowed; no executables, objects or callables."""
    if depth > 12:
        raise PlanError(f"{label} is too deeply nested")
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise PlanError(f"{label} must be finite")
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, f"{label}[{index}]", depth + 1) for index, item in enumerate(value)]
    if isinstance(value, Mapping):
        return {
            _text(key, f"{label} key", 1, 80): _json_safe(item, f"{label}.{key}", depth + 1)
            for key, item in value.items()
        }
    raise PlanError(f"{label} is not JSON-safe")


def _optional_text(data: dict[str, Any], key: str, label: str, maximum: int = 500) -> str:
    return _text(data.get(key, ""), f"{label}.{key}", 0, maximum)


def _optional_meta(data: dict[str, Any], label: str) -> dict[str, Any]:
    return _json_safe(data.get("metadata", {}), f"{label}.metadata")


@dataclass(frozen=True)
class SourceSpec:
    """Identity and immutable media facts for an already-generated clip."""

    id: str
    path: str
    size: int
    mtime: float
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    has_video: bool
    sha256: str | None = None

    @classmethod
    def from_mapping(cls, value: Any) -> "SourceSpec":
        label = "source"
        data = _mapping(value, label)
        _keys(data, {item.name for item in fields(cls)}, label,
              ("id", "path", "duration", "width", "height"))
        digest = data.get("sha256")
        if digest is not None:
            digest = _text(digest, "source.sha256", 64, 64, _SHA256).lower()
        return cls(
            id=_text(data["id"], "source.id", 1, 120, _NAME),
            path=_text(data["path"], "source.path", 1, 1000),
            size=int(_number(data.get("size", 0), "source.size", 0, integer=True)),
            mtime=float(_number(data.get("mtime", 0), "source.mtime", 0)),
            duration=_positive(data["duration"], "source.duration"),
            width=int(_number(data["width"], "source.width", 1, integer=True)),
            height=int(_number(data["height"], "source.height", 1, integer=True)),
            fps=float(_number(data.get("fps", 0), "source.fps", 0)),
            has_audio=_boolean(data.get("has_audio", True), "source.has_audio"),
            has_video=_boolean(data.get("has_video", True), "source.has_video"),
            sha256=digest,
        )

    def resolved_path(self) -> Path:
        return storage.validate_within_project(Path(self.path), "postclip source")

    def verify(self) -> Path:
        path = self.resolved_path()
        if not path.is_file() or path.suffix.lower() not in VIDEO_SUFFIXES:
            raise SourceError(f"source clip is missing or not a supported video: {path}")
        if str(path) != str(Path(self.path).resolve()):
            raise SourceError("source path changed after the plan was created")
        stat = path.stat()
        if self.size and stat.st_size != self.size:
            raise SourceError("source clip size changed after the plan was created")
        if self.mtime and abs(stat.st_mtime - self.mtime) > 0.001:
            raise SourceError("source clip changed after the plan was created")
        if self.sha256 and _file_digest(path) != self.sha256:
            raise SourceError("source clip checksum changed after the plan was created")
        return path


def describe_source(path: Any) -> SourceSpec:
    """Describe an existing clip with the project's FFprobe helper; never modifies it."""
    try:
        source = Path(path)
    except (TypeError, ValueError) as exc:
        raise SourceError("source path must be a path-like value") from exc
    source = storage.validate_within_project(source, "postclip source")
    if not source.is_file() or source.suffix.lower() not in VIDEO_SUFFIXES:
        raise SourceError(f"source clip is missing or not a supported video: {source}")
    try:
        info = media_probe.probe_media(source)
    except media_probe.MediaProbeError as exc:
        raise SourceError(str(exc)) from exc
    if not info.has_video or info.video_width <= 0 or info.video_height <= 0 or info.duration <= 0:
        raise SourceError("source clip has no usable video stream or duration")
    identity = media_probe.source_identity(source, info)
    digest = hashlib.sha256(str(source.resolve()).encode("utf-8")).hexdigest()[:16]
    return SourceSpec(
        id=f"clip-{digest}",
        path=str(source.resolve()),
        size=int(identity.get("size", 0)),
        mtime=float(identity.get("mtime", 0)),
        duration=float(info.duration),
        width=int(info.video_width),
        height=int(info.video_height),
        fps=float(info.video_frame_rate),
        has_audio=bool(info.has_audio),
        has_video=bool(info.has_video),
    )


@dataclass(frozen=True)
class OutputSpec:
    """Output identity and explicit authorization for any future duration change."""

    name: str
    preserve_duration: bool = True
    trim: bool = False
    timeline_duration: float = 0.0
    notes: str = ""

    @classmethod
    def from_mapping(cls, value: Any) -> "OutputSpec":
        data = _mapping(value, "output")
        _keys(data, set(OutputSpec.__dataclass_fields__), "output", ("name",))
        return cls(
            name=_text(data["name"], "output.name", 1, 80, _NAME),
            preserve_duration=_boolean(data.get("preserve_duration", True), "output.preserve_duration"),
            trim=_boolean(data.get("trim", False), "output.trim"),
            timeline_duration=float(_number(data.get("timeline_duration", 0), "output.timeline_duration", 0)),
            notes=_optional_text(data, "notes", "output", 500),
        )


@dataclass(frozen=True)
class TimelineSegment:
    """A validated, non-overlapping piece of an already-generated clip."""

    id: str
    start: float
    end: float
    source_start: float
    source_end: float
    label: str = ""
    kind: str = "segment"
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Any, index: int) -> "TimelineSegment":
        label = f"timeline[{index}]"
        data = _mapping(value, label)
        _keys(data, set(TimelineSegment.__dataclass_fields__), label,
              ("id", "start", "end", "source_start", "source_end"))
        start, end = _interval(data["start"], data["end"], label)
        source_start, source_end = _interval(data["source_start"], data["source_end"], f"{label}.source")
        return cls(
            id=_text(data["id"], f"{label}.id", 1, 80, _NAME),
            start=start,
            end=end,
            source_start=source_start,
            source_end=source_end,
            label=_optional_text(data, "label", label, 120),
            kind=_choice(data.get("kind", "segment"), frozenset({"segment", "beat", "action", "dialogue"}), f"{label}.kind"),
            enabled=_boolean(data.get("enabled", True), f"{label}.enabled"),
            metadata=_optional_meta(data, label),
        )


@dataclass(frozen=True)
class ColorGrade:
    enabled: bool = False
    profile: str = "neutral"
    exposure: float = 0.0
    contrast: float = 1.0
    saturation: float = 1.0
    temperature: float = 0.0
    highlights: float = 0.0
    shadows: float = 0.0
    notes: str = ""

    @classmethod
    def from_mapping(cls, value: Any) -> "ColorGrade":
        data = _mapping(value, "decisions.color_grade")
        _keys(data, set(ColorGrade.__dataclass_fields__), "decisions.color_grade")
        return cls(
            enabled=_boolean(data.get("enabled", False), "color_grade.enabled"),
            profile=_choice(data.get("profile", "neutral"), frozenset({"neutral", "warm", "cool", "teal_orange", "custom"}), "color_grade.profile"),
            exposure=float(_number(data.get("exposure", 0), "color_grade.exposure", -3, 3)),
            contrast=float(_number(data.get("contrast", 1), "color_grade.contrast", 0, 3)),
            saturation=float(_number(data.get("saturation", 1), "color_grade.saturation", 0, 3)),
            temperature=float(_number(data.get("temperature", 0), "color_grade.temperature", -1, 1)),
            highlights=float(_number(data.get("highlights", 0), "color_grade.highlights", -1, 1)),
            shadows=float(_number(data.get("shadows", 0), "color_grade.shadows", -1, 1)),
            notes=_optional_text(data, "notes", "color_grade", 500),
        )


@dataclass(frozen=True)
class CameraMotion:
    enabled: bool = False
    mode: str = "none"
    scale_start: float = 1.0
    scale_end: float = 1.0
    x_start: float = 0.5
    x_end: float = 0.5
    y_start: float = 0.5
    y_end: float = 0.5
    easing: str = "linear"

    @classmethod
    def from_mapping(cls, value: Any) -> "CameraMotion":
        data = _mapping(value, "decisions.camera")
        _keys(data, set(CameraMotion.__dataclass_fields__), "decisions.camera")
        modes = frozenset({"none", "zoom_in", "zoom_out", "pan_left", "pan_right", "push_in", "pull_out"})
        return cls(
            enabled=_boolean(data.get("enabled", False), "camera.enabled"),
            mode=_choice(data.get("mode", "none"), modes, "camera.mode"),
            scale_start=float(_number(data.get("scale_start", 1), "camera.scale_start", 0.5, 4)),
            scale_end=float(_number(data.get("scale_end", 1), "camera.scale_end", 0.5, 4)),
            x_start=float(_number(data.get("x_start", 0.5), "camera.x_start", 0, 1)),
            x_end=float(_number(data.get("x_end", 0.5), "camera.x_end", 0, 1)),
            y_start=float(_number(data.get("y_start", 0.5), "camera.y_start", 0, 1)),
            y_end=float(_number(data.get("y_end", 0.5), "camera.y_end", 0, 1)),
            easing=_choice(data.get("easing", "linear"), _EASINGS, "camera.easing"),
        )


_EASINGS = frozenset({"linear", "ease_in", "ease_out", "ease_in_out"})


@dataclass(frozen=True)
class TransitionDecision:
    id: str
    start: float
    duration: float = 0.0
    kind: str = "cut"
    easing: str = "linear"
    enabled: bool = True

    @classmethod
    def from_mapping(cls, value: Any, index: int) -> "TransitionDecision":
        label = f"decisions.transitions[{index}]"
        data = _mapping(value, label)
        _keys(data, set(TransitionDecision.__dataclass_fields__), label, ("id", "start"))
        return cls(
            id=_text(data["id"], f"{label}.id", 1, 80, _NAME),
            start=float(_number(data["start"], f"{label}.start", 0)),
            duration=float(_number(data.get("duration", 0), f"{label}.duration", 0)),
            kind=_choice(data.get("kind", "cut"), frozenset({"cut", "fade", "dissolve", "wipe", "morph"}), f"{label}.kind"),
            easing=_choice(data.get("easing", "linear"), _EASINGS, f"{label}.easing"),
            enabled=_boolean(data.get("enabled", True), f"{label}.enabled"),
        )


@dataclass(frozen=True)
class EventEffect:
    id: str
    start: float
    end: float
    kind: str = "none"
    trigger: str = "manual"
    intensity: float = 0.0
    enabled: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_mapping(cls, value: Any, index: int) -> "EventEffect":
        label = f"decisions.effects[{index}]"
        data = _mapping(value, label)
        _keys(data, set(EventEffect.__dataclass_fields__), label, ("id", "start", "end"))
        start, end = _interval(data["start"], data["end"], label)
        return cls(
            id=_text(data["id"], f"{label}.id", 1, 80, _NAME),
            start=start,
            end=end,
            kind=_choice(data.get("kind", "none"), frozenset({"none", "impact", "flash", "shake", "action", "motion_blur"}), f"{label}.kind"),
            trigger=_choice(data.get("trigger", "manual"), frozenset({"manual", "audio", "action"}), f"{label}.trigger"),
            intensity=float(_number(data.get("intensity", 0), f"{label}.intensity", 0, 1)),
            enabled=_boolean(data.get("enabled", True), f"{label}.enabled"),
            metadata=_optional_meta(data, label),
        )


@dataclass(frozen=True)
class SpeedRamp:
    id: str
    start: float
    end: float
    factor: float = 1.0
    easing: str = "linear"
    enabled: bool = True

    @classmethod
    def from_mapping(cls, value: Any, index: int) -> "SpeedRamp":
        label = f"decisions.speed[{index}]"
        data = _mapping(value, label)
        _keys(data, set(SpeedRamp.__dataclass_fields__), label, ("id", "start", "end"))
        start, end = _interval(data["start"], data["end"], label)
        return cls(
            id=_text(data["id"], f"{label}.id", 1, 80, _NAME),
            start=start,
            end=end,
            factor=float(_number(data.get("factor", 1), f"{label}.factor", 0.1, 10)),
            easing=_choice(data.get("easing", "linear"), _EASINGS, f"{label}.easing"),
            enabled=_boolean(data.get("enabled", True), f"{label}.enabled"),
        )


@dataclass(frozen=True)
class MotionBlurDecision:
    enabled: bool = False
    mode: str = "none"
    shutter: float = 0.0
    samples: int = 1

    @classmethod
    def from_mapping(cls, value: Any) -> "MotionBlurDecision":
        data = _mapping(value, "decisions.motion_blur")
        _keys(data, set(MotionBlurDecision.__dataclass_fields__), "decisions.motion_blur")
        return cls(
            enabled=_boolean(data.get("enabled", False), "motion_blur.enabled"),
            mode=_choice(data.get("mode", "none"), frozenset({"none", "uniform", "directional"}), "motion_blur.mode"),
            shutter=float(_number(data.get("shutter", 0), "motion_blur.shutter", 0, 1)),
            samples=int(_number(data.get("samples", 1), "motion_blur.samples", 1, 16, integer=True)),
        )


@dataclass(frozen=True)
class FinishingDecision:
    enabled: bool = False
    grain: float = 0.0
    vignette: float = 0.0
    sharpen: float = 0.0
    halation: float = 0.0
    letterbox: bool = False

    @classmethod
    def from_mapping(cls, value: Any) -> "FinishingDecision":
        data = _mapping(value, "decisions.finishing")
        _keys(data, set(FinishingDecision.__dataclass_fields__), "decisions.finishing")
        return cls(
            enabled=_boolean(data.get("enabled", False), "finishing.enabled"),
            grain=float(_number(data.get("grain", 0), "finishing.grain", 0, 1)),
            vignette=float(_number(data.get("vignette", 0), "finishing.vignette", 0, 1)),
            sharpen=float(_number(data.get("sharpen", 0), "finishing.sharpen", 0, 1)),
            halation=float(_number(data.get("halation", 0), "finishing.halation", 0, 1)),
            letterbox=_boolean(data.get("letterbox", False), "finishing.letterbox"),
        )


@dataclass(frozen=True)
class AudioSyncDecision:
    enabled: bool = False
    mode: str = "none"
    sensitivity: float = 0.0
    offset: float = 0.0
    max_shift: float = 0.0
    source: str = "clip_audio"

    @classmethod
    def from_mapping(cls, value: Any) -> "AudioSyncDecision":
        data = _mapping(value, "decisions.audio_sync")
        _keys(data, set(AudioSyncDecision.__dataclass_fields__), "decisions.audio_sync")
        return cls(
            enabled=_boolean(data.get("enabled", False), "audio_sync.enabled"),
            mode=_choice(data.get("mode", "none"), frozenset({"none", "beat", "transient", "voice"}), "audio_sync.mode"),
            sensitivity=float(_number(data.get("sensitivity", 0), "audio_sync.sensitivity", 0, 1)),
            offset=float(_number(data.get("offset", 0), "audio_sync.offset")),
            max_shift=float(_number(data.get("max_shift", 0), "audio_sync.max_shift", 0)),
            source=_text(data.get("source", "clip_audio"), "audio_sync.source", 1, 80),
        )


@dataclass(frozen=True)
class Decisions:
    """Structured future decisions. Phase 1 stores and validates them; it never renders them."""

    color_grade: ColorGrade = field(default_factory=ColorGrade)
    camera: CameraMotion = field(default_factory=CameraMotion)
    transitions: tuple[TransitionDecision, ...] = ()
    effects: tuple[EventEffect, ...] = ()
    speed: tuple[SpeedRamp, ...] = ()
    motion_blur: MotionBlurDecision = field(default_factory=MotionBlurDecision)
    finishing: FinishingDecision = field(default_factory=FinishingDecision)
    audio_sync: AudioSyncDecision = field(default_factory=AudioSyncDecision)

    @classmethod
    def from_mapping(cls, value: Any) -> "Decisions":
        data = _mapping(value, "decisions")
        _keys(data, set(Decisions.__dataclass_fields__), "decisions")
        return cls(
            color_grade=ColorGrade.from_mapping(data.get("color_grade", {})),
            camera=CameraMotion.from_mapping(data.get("camera", {})),
            transitions=tuple(TransitionDecision.from_mapping(item, i) for i, item in enumerate(_items(data.get("transitions", []), "decisions.transitions"))),
            effects=tuple(EventEffect.from_mapping(item, i) for i, item in enumerate(_items(data.get("effects", []), "decisions.effects"))),
            speed=tuple(SpeedRamp.from_mapping(item, i) for i, item in enumerate(_items(data.get("speed", []), "decisions.speed"))),
            motion_blur=MotionBlurDecision.from_mapping(data.get("motion_blur", {})),
            finishing=FinishingDecision.from_mapping(data.get("finishing", {})),
            audio_sync=AudioSyncDecision.from_mapping(data.get("audio_sync", {})),
        )


@dataclass(frozen=True)
class ProcessingOptions:
    dry_run: bool = False
    preview: bool = False
    keep_intermediates: bool = False
    deterministic: bool = True
    seed: int = 0
    threads: int = 0

    @classmethod
    def from_mapping(cls, value: Any) -> "ProcessingOptions":
        data = _mapping(value, "processing")
        _keys(data, set(ProcessingOptions.__dataclass_fields__), "processing")
        return cls(
            dry_run=_boolean(data.get("dry_run", False), "processing.dry_run"),
            preview=_boolean(data.get("preview", False), "processing.preview"),
            keep_intermediates=_boolean(data.get("keep_intermediates", False), "processing.keep_intermediates"),
            deterministic=_boolean(data.get("deterministic", True), "processing.deterministic"),
            seed=int(_number(data.get("seed", 0), "processing.seed", 0, 2**31 - 1, integer=True)),
            threads=int(_number(data.get("threads", 0), "processing.threads", 0, 256, integer=True)),
        )


@dataclass(frozen=True)
class RenderSpec:
    width: int = 1080
    height: int = 1920
    fps: float = 30.0
    video_codec: str = "libx264"
    audio_codec: str = "aac"
    pixel_format: str = "yuv420p"
    crf: int = 20
    preset: str = "fast"
    container: str = "mp4"

    @classmethod
    def from_mapping(cls, value: Any) -> "RenderSpec":
        data = _mapping(value, "render")
        _keys(data, set(RenderSpec.__dataclass_fields__), "render")
        return cls(
            width=int(_number(data.get("width", 1080), "render.width", 2, integer=True)),
            height=int(_number(data.get("height", 1920), "render.height", 2, integer=True)),
            fps=float(_number(data.get("fps", 30), "render.fps", 0, 240)),
            video_codec=_text(data.get("video_codec", "libx264"), "render.video_codec", 1, 60),
            audio_codec=_text(data.get("audio_codec", "aac"), "render.audio_codec", 1, 60),
            pixel_format=_text(data.get("pixel_format", "yuv420p"), "render.pixel_format", 1, 40),
            crf=int(_number(data.get("crf", 20), "render.crf", 0, 51, integer=True)),
            preset=_choice(data.get("preset", "fast"), frozenset({"ultrafast", "fast", "medium", "slow"}), "render.preset"),
            container=_choice(data.get("container", "mp4"), frozenset({"mp4"}), "render.container"),
        )


@dataclass(frozen=True)
class ValidationSpec:
    checked: bool = False
    level: str = "draft"
    issues: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, value: Any) -> "ValidationSpec":
        data = _mapping(value, "validation")
        _keys(data, set(ValidationSpec.__dataclass_fields__), "validation")
        issues = tuple(_text(item, "validation.issue", 1, 300) for item in _items(data.get("issues", []), "validation.issues"))
        return cls(
            checked=_boolean(data.get("checked", False), "validation.checked"),
            level=_choice(data.get("level", "draft"), frozenset({"draft", "ready"}), "validation.level"),
            issues=issues,
        )


@dataclass(frozen=True)
class EditPlan:
    """Complete, JSON-safe description of a future post-clip edit."""

    id: str
    source: SourceSpec
    output: OutputSpec
    timeline: tuple[TimelineSegment, ...]
    decisions: Decisions = field(default_factory=Decisions)
    render: RenderSpec = field(default_factory=RenderSpec)
    processing: ProcessingOptions = field(default_factory=ProcessingOptions)
    validation: ValidationSpec = field(default_factory=ValidationSpec)
    metadata: dict[str, Any] = field(default_factory=dict)
    engine_version: str = ENGINE_VERSION
    plan_version: int = PLAN_VERSION

    @classmethod
    def from_mapping(cls, value: Any) -> "EditPlan":
        data = _mapping(value, "plan")
        _keys(data, set(EditPlan.__dataclass_fields__), "plan",
              ("id", "source", "output", "timeline"))
        version = int(_number(data.get("plan_version", PLAN_VERSION), "plan.plan_version", 1, PLAN_VERSION, integer=True))
        if version != PLAN_VERSION:
            raise PlanError(f"unsupported plan version: {version}")
        engine = _text(data.get("engine_version", ENGINE_VERSION), "plan.engine_version", 1, 40)
        return cls(
            id=_text(data["id"], "plan.id", 1, 80, _NAME),
            source=SourceSpec.from_mapping(data["source"]),
            output=OutputSpec.from_mapping(data["output"]),
            timeline=tuple(TimelineSegment.from_mapping(item, i) for i, item in enumerate(_items(data["timeline"], "plan.timeline"))),
            decisions=Decisions.from_mapping(data.get("decisions", {})),
            render=RenderSpec.from_mapping(data.get("render", {})),
            processing=ProcessingOptions.from_mapping(data.get("processing", {})),
            validation=ValidationSpec.from_mapping(data.get("validation", {})),
            metadata=_json_safe(data.get("metadata", {}), "plan.metadata"),
            engine_version=engine,
            plan_version=version,
        )

    @classmethod
    def from_json(cls, text: str | bytes) -> "EditPlan":
        if isinstance(text, bytes):
            if len(text) > MAX_PLAN_BYTES:
                raise PlanError("edit plan is too large")
            text = text.decode("utf-8")
        if not isinstance(text, str):
            raise PlanError("edit plan must be JSON text")
        if len(text.encode("utf-8")) > MAX_PLAN_BYTES:
            raise PlanError("edit plan is too large")
        try:
            document = json.loads(text)
        except (ValueError, UnicodeError) as exc:
            raise PlanError("edit plan is not valid JSON") from exc
        return cls.from_mapping(document)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, indent=2)


@dataclass(frozen=True)
class RenderIntent:
    """Boundary passed to a future renderer. Contains paths and validation only, no effects."""

    plan_id: str
    plan_digest: str
    source_path: str
    output_path: str
    output_root: str
    requires_renderer: bool = True
    effects_enabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def plan_digest(plan: EditPlan) -> str:
    payload = json.dumps(plan.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def new_plan(source: SourceSpec | Any, name: str | None = None) -> EditPlan:
    """Create a conservative full-duration plan; every future decision stays disabled."""
    source_spec = source if isinstance(source, SourceSpec) else describe_source(source)
    plan_name = _text(name or source_spec.id, "output.name", 1, 80, _NAME)
    width = source_spec.width if source_spec.width % 2 == 0 else source_spec.width - 1
    height = source_spec.height if source_spec.height % 2 == 0 else source_spec.height - 1
    return EditPlan(
        id=plan_name,
        source=source_spec,
        output=OutputSpec(name=plan_name, timeline_duration=source_spec.duration),
        timeline=(TimelineSegment("segment-1", 0.0, source_spec.duration, 0.0, source_spec.duration, "full clip"),),
        render=RenderSpec(width=max(2, width), height=max(2, height), fps=source_spec.fps or 30.0),
    )


def output_root(data_root: Any | None = None) -> Path:
    base = Path(data_root) if data_root is not None else storage.DATA
    base = storage.validate_within_project(base, "postclip data root")
    return storage.validate_within_project(base / "postclip", "postclip output root")


def resolve_output_path(source_path: Any, name: str | Path, data_root: Any | None = None,
                        create_parent: bool = False, allow_overwrite: bool = False) -> Path:
    """Resolve a safe .mp4 output under the isolated engine root."""
    root = output_root(data_root)
    candidate = Path(name)
    candidate = candidate if candidate.is_absolute() else root / candidate
    target = storage.validate_within_project(candidate, "postclip output")
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise OutputSafetyError(f"output must stay inside {root}") from exc
    if target.suffix.lower() != ".mp4":
        raise OutputSafetyError("postclip output must be an .mp4 file")
    source = storage.validate_within_project(Path(source_path), "postclip source").resolve()
    if target == source or source.is_relative_to(target.parent):
        raise OutputSafetyError("postclip output must never overwrite or contain the source clip")
    if target.exists():
        if target.is_dir() or not allow_overwrite:
            raise OutputSafetyError(f"output already exists: {target}")
    if create_parent:
        target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _covered(segments: tuple[TimelineSegment, ...], start: float, end: float) -> bool:
    cursor = start
    for segment in segments:
        if not segment.enabled:
            continue
        if segment.start <= cursor + 1e-6 and segment.end > cursor:
            cursor = segment.end
            if cursor >= end - 1e-6:
                return True
    return False


def validate_plan(plan: EditPlan, verify_source: bool = False) -> tuple[str, ...]:
    """Return all safety issues; an empty tuple means the plan is safe to prepare."""
    issues: list[str] = []
    if plan.plan_version != PLAN_VERSION:
        issues.append("unsupported plan version")
    if not _NAME.fullmatch(plan.id):
        issues.append("invalid plan id")
    if not _NAME.fullmatch(plan.output.name):
        issues.append("invalid output name")
    try:
        resolved = plan.source.verify() if verify_source else plan.source.resolved_path()
    except (PostClipError, storage.StorageError, OSError) as exc:
        issues.append(str(exc))
        resolved = None
    duration = plan.source.duration
    if not math.isfinite(duration) or duration <= 0:
        issues.append("source duration must be positive and finite")
        duration = 0.0

    enabled = tuple(segment for segment in plan.timeline if segment.enabled)
    if not enabled:
        issues.append("timeline has no enabled segments")
        enabled = ()
    previous_end = 0.0
    for index, segment in enumerate(plan.timeline):
        if segment.end <= segment.start:
            issues.append(f"segment {segment.id} has an invalid interval")
        if segment.start < 0 or segment.end > duration + 1e-6:
            issues.append(f"segment {segment.id} is outside the source duration")
        if segment.source_end <= segment.source_start or segment.source_start < 0 or segment.source_end > duration + 1e-6:
            issues.append(f"segment {segment.id} has an invalid source interval")
        if abs((segment.end - segment.start) - (segment.source_end - segment.source_start)) > 1e-6:
            issues.append(f"segment {segment.id} silently changes timeline mapping")
        if segment.enabled:
            if segment.start + 1e-6 < previous_end:
                issues.append(f"segment {segment.id} overlaps the previous segment")
            previous_end = max(previous_end, segment.end)

    timeline_duration = sum(segment.end - segment.start for segment in enabled)
    if timeline_duration <= 0:
        issues.append("timeline duration must be positive")
    if plan.output.preserve_duration:
        if abs(timeline_duration - duration) > 1e-6:
            issues.append("preserve_duration requires the full source timeline")
        if enabled and (abs(enabled[0].start) > 1e-6 or abs(enabled[-1].end - duration) > 1e-6):
            issues.append("enabled segments must cover the full source clip")
    else:
        if not plan.output.trim:
            issues.append("changing duration requires output.trim=true")
        if timeline_duration > duration + 1e-6:
            issues.append("timeline duration exceeds the source duration")
    if abs(plan.output.timeline_duration - timeline_duration) > 1e-6:
        issues.append("output.timeline_duration does not match the timeline")

    for index, transition in enumerate(plan.decisions.transitions):
        if transition.enabled and not _covered(enabled, transition.start, transition.start + transition.duration):
            issues.append(f"transition {transition.id} is outside covered timeline")
    for index, effect in enumerate(plan.decisions.effects):
        if effect.enabled and not _covered(enabled, effect.start, effect.end):
            issues.append(f"effect {effect.id} is outside covered timeline")
    for index, ramp in enumerate(plan.decisions.speed):
        if ramp.enabled and not _covered(enabled, ramp.start, ramp.end):
            issues.append(f"speed ramp {ramp.id} is outside covered timeline")
        if ramp.enabled and abs(ramp.factor - 1.0) > 1e-6:
            issues.append(f"speed ramp {ramp.id} requires a future authorized phase")

    if plan.render.width % 2 or plan.render.height % 2 or plan.render.width < 2 or plan.render.height < 2:
        issues.append("render dimensions must be positive even numbers")
    if plan.render.fps <= 0:
        issues.append("render fps must be positive")
    if plan.validation.level == "ready" and (not plan.validation.checked or plan.validation.issues):
        issues.append("validation level cannot be ready with unchecked or unresolved issues")
    if resolved is not None and plan.source.path != str(resolved):
        issues.append("source identity path changed")
    return tuple(issues)


def require_valid_plan(plan: EditPlan, verify_source: bool = False) -> EditPlan:
    issues = validate_plan(plan, verify_source=verify_source)
    if issues:
        raise PlanError("invalid edit plan: " + "; ".join(issues))
    return plan


def prepare_render(plan: EditPlan, name: str | None = None, data_root: Any | None = None,
                   allow_overwrite: bool = False) -> RenderIntent:
    """Validate and prepare a future render without running FFmpeg or writing media."""
    require_valid_plan(plan, verify_source=True)
    root = output_root(data_root)
    target_name = name or plan.output.name
    if not _NAME.fullmatch(target_name):
        raise OutputSafetyError("invalid output name")
    target = resolve_output_path(plan.source.path, target_name + ".mp4", data_root,
                                 create_parent=True, allow_overwrite=allow_overwrite)
    return RenderIntent(
        plan_id=plan.id,
        plan_digest=plan_digest(plan),
        source_path=str(Path(plan.source.path).resolve()),
        output_path=str(target),
        output_root=str(root),
    )


def save_plan(plan: EditPlan, data_root: Any | None = None) -> Path:
    """Atomically store a validated plan under the isolated engine root."""
    require_valid_plan(plan)
    folder = output_root(data_root) / "plans"
    folder.mkdir(parents=True, exist_ok=True)
    target = storage.validate_within_project(folder / f"{plan.id}.json", "postclip plan")
    temporary = storage.validate_within_project(target.with_suffix(".json.tmp"), "postclip plan temp")
    temporary.write_text(plan.to_json(), encoding="utf-8")
    temporary.replace(target)
    return target


def load_plan(path: Any, data_root: Any | None = None) -> EditPlan:
    """Read only plans stored inside the isolated engine root."""
    root = output_root(data_root)
    candidate = Path(path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise OutputSafetyError(f"plan must be inside {root}") from exc
    if not candidate.is_file():
        raise PlanError(f"plan file is missing: {candidate}")
    if candidate.stat().st_size > MAX_PLAN_BYTES:
        raise PlanError("edit plan is too large")
    try:
        plan = EditPlan.from_json(candidate.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise PlanError("edit plan could not be read") from exc
    require_valid_plan(plan)
    return plan
