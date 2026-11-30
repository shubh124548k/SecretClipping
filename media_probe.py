"""Small FFprobe helpers shared by Stage 3 audio and visual evidence extractors."""
from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from timeline import finite_decimal


class MediaProbeError(RuntimeError):
    """Raised when a source cannot be probed or its metadata is unusable."""


@dataclass(frozen=True)
class MediaInfo:
    """Bounded, JSON-safe summary of the streams needed by Stage 3."""

    path: str
    duration: float
    has_audio: bool
    has_video: bool
    audio_channels: int
    audio_sample_rate: int
    video_width: int
    video_height: int
    video_frame_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "duration": self.duration,
            "has_audio": self.has_audio,
            "has_video": self.has_video,
            "audio_channels": self.audio_channels,
            "audio_sample_rate": self.audio_sample_rate,
            "video_width": self.video_width,
            "video_height": self.video_height,
            "video_frame_rate": self.video_frame_rate,
        }


def resolve_source_path(source: Any) -> Path:
    """Accept a path or a Stage 2 source identity mapping containing ``path``."""
    if isinstance(source, Mapping):
        raw = source.get("path")
        if not isinstance(raw, (str, Path)) or not str(raw):
            raise MediaProbeError("source identity has no usable path")
        return Path(raw)
    if isinstance(source, (str, Path)) and str(source):
        return Path(source)
    raise MediaProbeError("source must be a path or a mapping with a path")


def _finite_float(value: Any, name: str, default: float = 0.0) -> float:
    try:
        number = finite_decimal(float(value), name)
    except (TypeError, ValueError):
        return default
    return float(number)


def _frame_rate(raw: Any) -> float:
    if not raw or raw in ("0/0", "N/A"):
        return 0.0
    try:
        value = float(Fraction(str(raw)))
    except (ValueError, ZeroDivisionError):
        return 0.0
    return value if value > 0 else 0.0


def probe_media(source: Any, timeout: float = 15.0) -> MediaInfo:
    """Read stream presence and duration; never decodes media frames."""
    path = resolve_source_path(source)
    if not path.is_file():
        raise MediaProbeError(f"source file is missing: {path}")
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            check=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaProbeError(f"ffprobe failed: {exc}") from exc
    try:
        document = json.loads(result.stdout)
    except ValueError as exc:
        raise MediaProbeError("ffprobe returned invalid JSON") from exc
    if not isinstance(document, dict):
        raise MediaProbeError("ffprobe payload is not an object")

    streams = document.get("streams")
    if not isinstance(streams, list):
        streams = []
    audio = [item for item in streams if isinstance(item, dict) and item.get("codec_type") == "audio"]
    video = [item for item in streams if isinstance(item, dict) and item.get("codec_type") == "video"]
    first_audio = audio[0] if audio else {}
    first_video = video[0] if video else {}
    fmt = document.get("format")
    fmt = fmt if isinstance(fmt, dict) else {}

    duration = _finite_float(fmt.get("duration"), "format.duration")
    if duration <= 0:
        candidates = [item.get("duration") for item in streams if isinstance(item, dict)]
        duration = max((_finite_float(item, "stream.duration") for item in candidates), default=0.0)

    return MediaInfo(
        path=str(path.resolve()),
        duration=duration,
        has_audio=bool(audio),
        has_video=bool(video),
        audio_channels=int(_finite_float(first_audio.get("channels", 0), "audio.channels")),
        audio_sample_rate=int(_finite_float(first_audio.get("sample_rate", 0), "audio.sample_rate")),
        video_width=int(_finite_float(first_video.get("width", 0), "video.width")),
        video_height=int(_finite_float(first_video.get("height", 0), "video.height")),
        video_frame_rate=_frame_rate(first_video.get("r_frame_rate")),
    )


def source_identity(source: Any, info: MediaInfo | None = None) -> dict[str, Any]:
    """Return a stable, JSON-safe source identity for evidence records."""
    if isinstance(source, Mapping) and source:
        identity = dict(source)
        if "path" in identity:
            identity["path"] = str(identity["path"])
        return identity
    path = resolve_source_path(source)
    try:
        stat = path.stat()
        size = int(stat.st_size)
        mtime = round(float(stat.st_mtime), 6)
    except OSError:
        size = 0
        mtime = 0.0
    identity: dict[str, Any] = {
        "path": str(path.resolve()),
        "size": size,
        "mtime": mtime,
    }
    if info is not None:
        identity.update(info.to_dict())
    return identity


def validate_interval(start: Any, end: Any, name: str = "interval") -> tuple[float, float]:
    """Return a finite, positive interval as floats."""
    start_d = finite_decimal(start, f"{name}.start")
    end_d = finite_decimal(end, f"{name}.end")
    if end_d <= start_d:
        raise ValueError(f"{name} end must be after start")
    return float(start_d), float(end_d)
