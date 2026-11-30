"""Bounded, time-indexed visual activity evidence using FFmpeg and OpenCV.

Frames are sampled at low resolution, read one at a time and discarded after a
frame-difference measurement. This module reports motion and scene-change
indications only; it performs no object recognition or semantic understanding.
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Mapping
from typing import Any

import cv2
import numpy as np

from evidence import EvidenceRecord, EvidenceStatus, EvidenceType
from media_probe import (
    MediaProbeError,
    probe_media,
    resolve_source_path,
    validate_interval,
)
from media_probe import (
    source_identity as build_source_identity,
)
from timeline import finite_decimal

FPS = 2.0
WIDTH = 160
HEIGHT = 90
MAX_FRAMES = 1200
CUT_THRESHOLD = 25.0
ACTIVE_THRESHOLD = 2.0
STABLE_THRESHOLD = 0.75


def _positive_number(value: Any, name: str) -> float:
    number = finite_decimal(value, name)
    if number <= 0:
        raise ValueError(f"{name} must be positive")
    return float(number)


def _nonnegative_number(value: Any, name: str) -> float:
    number = finite_decimal(value, name)
    if number < 0:
        raise ValueError(f"{name} cannot be negative")
    return float(number)


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a positive integer")
    number = _positive_number(value, name)
    result = int(number)
    if result != number:
        raise ValueError(f"{name} must be a positive integer")
    return result


def _read_exact(stream: Any, size: int) -> bytes:
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        piece = stream.read(remaining)
        if not piece:
            break
        parts.append(piece)
        remaining -= len(piece)
    return b"".join(parts)


def _temporal_distribution(
    samples: list[dict[str, Any]],
    start: float,
    end: float,
) -> list[dict[str, Any]]:
    buckets: dict[int, list[float]] = {}
    for item in samples:
        second = int(item["start"] - start)
        buckets.setdefault(second, []).append(item["mean_abs_diff"])
    output: list[dict[str, Any]] = []
    for second in sorted(buckets):
        values = buckets[second]
        bucket_start = start + second
        output.append(
            {
                "start": round(bucket_start, 6),
                "end": round(min(bucket_start + 1.0, end), 6),
                "mean_abs_diff": float(sum(values) / len(values)),
                "samples": len(values),
            }
        )
    return output


def extract_visual_evidence(
    source: Any,
    chunk: Any,
    source_identity: Mapping[str, Any] | None = None,
    parameters: Mapping[str, Any] | None = None,
    *,
    ffmpeg: str | None = None,
    fps: float | None = None,
    width: int | None = None,
    height: int | None = None,
    max_frames: int | None = None,
    cut_threshold: float | None = None,
    active_threshold: float | None = None,
    timeout: float | None = None,
    info: Any = None,
) -> EvidenceRecord:
    """Extract visual activity measurements for one Stage 2 chunk core interval."""
    started = time.perf_counter()
    config = dict(parameters or {})
    ffmpeg = str(config.get("ffmpeg", "ffmpeg")) if ffmpeg is None else ffmpeg
    fps_value = float(config.get("fps", FPS)) if fps is None else float(fps)
    width_value = int(config.get("width", WIDTH)) if width is None else int(width)
    height_value = int(config.get("height", HEIGHT)) if height is None else int(height)
    limit_value = config.get("max_frames", MAX_FRAMES) if max_frames is None else max_frames
    cut_value = float(config.get("cut_threshold", CUT_THRESHOLD)) if cut_threshold is None else float(cut_threshold)
    active_value = (
        float(config.get("active_threshold", ACTIVE_THRESHOLD)) if active_threshold is None else float(active_threshold)
    )
    timeout_value = float(config.get("timeout", 60.0)) if timeout is None else float(timeout)

    sample_rate = _positive_number(fps_value, "fps")
    frame_width = _positive_int(width_value, "width")
    frame_height = _positive_int(height_value, "height")
    frame_limit = _positive_int(limit_value, "max_frames")
    cut = _positive_number(cut_value, "cut_threshold")
    active = _positive_number(active_value, "active_threshold")
    limit = _positive_number(timeout_value, "timeout")

    start, end = validate_interval(chunk.core_start, chunk.core_end, "chunk.core")
    duration = end - start
    resolved = dict(config)
    resolved.update(
        {
            "evidence_kind": "visual",
            "interval_source": "core",
            "start": start,
            "end": end,
            "fps": sample_rate,
            "width": frame_width,
            "height": frame_height,
            "max_frames": frame_limit,
            "cut_threshold": cut,
            "active_threshold": active,
            "timeout": limit,
            "ffmpeg": ffmpeg,
        }
    )
    expected_frames = max(0, int(duration * sample_rate))
    effective_limit = min(frame_limit, expected_frames + 2)
    resolved["effective_frame_limit"] = effective_limit
    try:
        fallback = build_source_identity(source)
    except MediaProbeError:
        fallback = {"path": str(resolve_source_path(source))}
    identity = dict(source_identity) if source_identity is not None else fallback

    def result(
        status: EvidenceStatus,
        measurements: dict[str, Any],
        events: list[dict[str, Any]] | None = None,
        errors: list[str] | None = None,
    ) -> EvidenceRecord:
        return EvidenceRecord.create(
            EvidenceType.VISUAL,
            identity,
            chunk,
            resolved,
            status,
            measurements,
            events or [],
            errors or [],
            time.perf_counter() - started,
        )

    try:
        if info is None:
            info = probe_media(source)
    except MediaProbeError as exc:
        return result(
            EvidenceStatus.FAILED,
            {"frames_processed": 0, "expected_frames": expected_frames},
            errors=[str(exc)],
        )
    if source_identity is None:
        identity = build_source_identity(source, info)
        resolved["source_hash_inputs"] = identity

    if not info.has_video:
        return result(
            EvidenceStatus.NO_VIDEO,
            {
                "frames_processed": 0,
                "expected_frames": expected_frames,
                "mean_abs_diff": None,
                "scene_change_count": 0,
                "sampled_frames": [],
                "temporal_distribution": [],
            },
        )

    frame_size = frame_width * frame_height
    frame_bytes = frame_size
    vf = f"fps={sample_rate:g},scale={frame_width}:{frame_height}"
    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-ss",
        f"{start:.6f}",
        "-t",
        f"{duration:.6f}",
        "-i",
        info.path,
        "-an",
        "-vf",
        vf,
        "-pix_fmt",
        "gray",
        "-f",
        "rawvideo",
        "pipe:1",
    ]
    samples: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    frames_processed = 0
    partial_bytes = 0
    truncated = False
    interval_limited = False
    process_error = ""
    previous: np.ndarray | None = None
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=frame_bytes * 4,
        )
        assert process.stdout is not None
        assert process.stderr is not None
        for index in range(effective_limit):
            frame_start = start + index / sample_rate
            if frame_start >= end:
                interval_limited = True
                break
            raw = _read_exact(process.stdout, frame_bytes)
            if not raw:
                break
            frames_processed += 1
            if len(raw) < frame_bytes:
                partial_bytes = len(raw)
                break
            current = np.frombuffer(raw, dtype=np.uint8).reshape(frame_height, frame_width)
            if previous is not None:
                diff = cv2.absdiff(current, previous)
                mean_diff = float(diff.mean())
                p90 = float(np.percentile(diff, 90))
                changed_fraction = float(np.count_nonzero(diff > active) / frame_size)
                sample = {
                    "start": round(frame_start, 6),
                    "end": round(min(frame_start + 1.0 / sample_rate, end), 6),
                    "mean_abs_diff": mean_diff,
                    "p90_abs_diff": p90,
                    "changed_fraction": changed_fraction,
                }
                samples.append(sample)
                if mean_diff >= cut:
                    events.append(
                        {
                            "type": "scene_change",
                            "start": sample["start"],
                            "end": sample["end"],
                            "mean_abs_diff": mean_diff,
                        }
                    )
                elif mean_diff >= active * 3.0:
                    events.append(
                        {
                            "type": "activity_burst",
                            "start": sample["start"],
                            "end": sample["end"],
                            "mean_abs_diff": mean_diff,
                        }
                    )
            previous = current
        else:
            truncated = True
        if truncated or interval_limited:
            process.kill()
            process.wait(timeout=5)
        else:
            process.wait(timeout=limit)
        stderr_text = process.stderr.read().decode("utf-8", errors="replace")
        returncode = process.returncode
        if returncode != 0 and not (truncated or interval_limited):
            process_error = stderr_text.strip()[-1000:] or f"ffmpeg exited with code {returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        process_error = str(exc)[:1000]
        truncated = False
        if process is not None and process.poll() is None:
            try:
                process.kill()
                process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError) as cleanup_exc:
                process_error += f"; cleanup failed: {cleanup_exc}"

    diffs = [item["mean_abs_diff"] for item in samples]
    scene_changes = [item for item in events if item["type"] == "scene_change"]
    measurements: dict[str, Any] = {
        "frames_processed": frames_processed,
        "frames_analyzed": len(samples),
        "expected_frames": expected_frames,
        "frame_bytes": frame_bytes,
        "max_frames": frame_limit,
        "effective_frame_limit": effective_limit,
        "mean_abs_diff": float(sum(diffs) / len(diffs)) if diffs else None,
        "max_abs_diff": max(diffs) if diffs else None,
        "active_frame_fraction": float(sum(1 for value in diffs if value >= active) / len(diffs)) if diffs else None,
        "stable_frame_fraction": float(sum(1 for value in diffs if value <= STABLE_THRESHOLD) / len(diffs))
        if diffs
        else None,
        "scene_change_count": len(scene_changes),
        "activity_burst_count": sum(1 for item in events if item["type"] == "activity_burst"),
        "temporal_distribution": _temporal_distribution(samples, start, end),
        "sampled_frames": samples,
    }
    errors: list[str] = []
    status = EvidenceStatus.OK
    if process_error:
        errors.append(process_error)
        status = EvidenceStatus.FAILED
    elif partial_bytes:
        errors.append(f"ignored partial final frame of {partial_bytes} bytes")
        status = EvidenceStatus.DEGRADED
    elif truncated:
        errors.append(f"frame limit reached at {effective_limit} sampled frames")
        status = EvidenceStatus.DEGRADED
    elif not samples:
        errors.append("no complete frame pairs in the bounded interval")
        status = EvidenceStatus.DEGRADED
    return result(status, measurements, events, errors)
