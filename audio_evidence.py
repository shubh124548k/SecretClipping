"""Bounded, time-indexed audio evidence extraction using local FFmpeg.

The extractor streams short PCM windows from a single timeline chunk. It never
loads a whole source into memory, never scores content and never claims that a
loud moment is important. Missing audio is reported as evidence of absence, not
as a zero-valued measurement.
"""
from __future__ import annotations

import subprocess
import time
from collections.abc import Mapping
from typing import Any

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

SAMPLE_RATE = 8000
WINDOW_SECONDS = 0.25
QUIET_THRESHOLD = 0.015
SILENCE_THRESHOLD = 0.003
LOUD_THRESHOLD = 0.06
TRANSITION_RATIO = 2.0
BANDS = (
    ("low", 0.0, 500.0),
    ("mid", 500.0, 2000.0),
    ("high", 2000.0, 4000.0),
)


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


def _merge_windows(
    windows: list[dict[str, Any]],
    predicate: Any,
    event_type: str,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    active: dict[str, Any] | None = None
    for window in windows:
        if predicate(window):
            if active is None:
                active = {
                    "type": event_type,
                    "start": window["start"],
                    "end": window["end"],
                    "min_rms": window["rms"],
                    "max_rms": window["rms"],
                }
            else:
                active["end"] = window["end"]
                active["min_rms"] = min(float(active["min_rms"]), window["rms"])
                active["max_rms"] = max(float(active["max_rms"]), window["rms"])
        elif active is not None:
            events.append(active)
            active = None
    if active is not None:
        events.append(active)
    return events


def _band_energies(samples: np.ndarray, sample_rate: int) -> dict[str, float]:
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2
    total = float(spectrum.sum()) + 1e-12
    bins_per_hz = len(samples) / sample_rate
    output: dict[str, float] = {}
    for name, low, high in BANDS:
        first = min(len(spectrum), round(low * bins_per_hz))
        last = min(len(spectrum), max(first + 1, round(high * bins_per_hz)))
        output[name] = float(spectrum[first:last].sum() / total)
    return output


def _temporal_distribution(
    windows: list[dict[str, Any]],
    start: float,
    end: float,
) -> list[dict[str, Any]]:
    buckets: dict[int, list[float]] = {}
    for window in windows:
        second = int(window["start"] - start)
        buckets.setdefault(second, []).append(window["rms"])
    output: list[dict[str, Any]] = []
    for second in sorted(buckets):
        values = buckets[second]
        bucket_start = start + second
        output.append(
            {
                "start": round(bucket_start, 6),
                "end": round(min(bucket_start + 1.0, end), 6),
                "mean_rms": float(sum(values) / len(values)),
                "windows": len(values),
            }
        )
    return output


def extract_audio_evidence(
    source: Any,
    chunk: Any,
    source_identity: Mapping[str, Any] | None = None,
    parameters: Mapping[str, Any] | None = None,
    *,
    ffmpeg: str | None = None,
    sample_rate: int | None = None,
    window_seconds: float | None = None,
    quiet_threshold: float | None = None,
    silence_threshold: float | None = None,
    loud_threshold: float | None = None,
    transition_ratio: float | None = None,
    timeout: float | None = None,
    info: Any = None,
) -> EvidenceRecord:
    """Extract audio measurements for one Stage 2 chunk core interval."""
    started = time.perf_counter()
    config = dict(parameters or {})
    ffmpeg = str(config.get("ffmpeg", "ffmpeg")) if ffmpeg is None else ffmpeg
    rate_value = int(config.get("sample_rate", SAMPLE_RATE)) if sample_rate is None else int(sample_rate)
    window_value = (
        float(config.get("window_seconds", WINDOW_SECONDS)) if window_seconds is None else float(window_seconds)
    )
    quiet_value = (
        float(config.get("quiet_threshold", QUIET_THRESHOLD)) if quiet_threshold is None else float(quiet_threshold)
    )
    silence_value = (
        float(config.get("silence_threshold", SILENCE_THRESHOLD))
        if silence_threshold is None
        else float(silence_threshold)
    )
    loud_value = float(config.get("loud_threshold", LOUD_THRESHOLD)) if loud_threshold is None else float(loud_threshold)
    ratio_value = (
        float(config.get("transition_ratio", TRANSITION_RATIO)) if transition_ratio is None else float(transition_ratio)
    )
    timeout_value = float(config.get("timeout", 60.0)) if timeout is None else float(timeout)

    rate = int(_positive_number(rate_value, "sample_rate"))
    window = _positive_number(window_value, "window_seconds")
    quiet = _nonnegative_number(quiet_value, "quiet_threshold")
    silence = _nonnegative_number(silence_value, "silence_threshold")
    loud = _nonnegative_number(loud_value, "loud_threshold")
    ratio = _positive_number(ratio_value, "transition_ratio")
    limit = _positive_number(timeout_value, "timeout")
    if silence > quiet:
        raise ValueError("silence_threshold cannot exceed quiet_threshold")

    start, end = validate_interval(chunk.core_start, chunk.core_end, "chunk.core")
    duration = end - start
    resolved = dict(config)
    resolved.update(
        {
            "evidence_kind": "audio",
            "interval_source": "core",
            "start": start,
            "end": end,
            "sample_rate": rate,
            "window_seconds": window,
            "quiet_threshold": quiet,
            "silence_threshold": silence,
            "loud_threshold": loud,
            "transition_ratio": ratio,
            "timeout": limit,
            "ffmpeg": ffmpeg,
        }
    )
    expected_windows = max(0, int(duration / window))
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
            EvidenceType.AUDIO,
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
            {"windows_analyzed": 0, "expected_windows": expected_windows},
            errors=[str(exc)],
        )
    if source_identity is None:
        identity = build_source_identity(source, info)
        resolved["source_hash_inputs"] = identity

    if not info.has_audio:
        return result(
            EvidenceStatus.NO_AUDIO,
            {
                "windows_analyzed": 0,
                "expected_windows": expected_windows,
                "mean_rms": None,
                "peak_amplitude": None,
                "band_energy": None,
                "temporal_distribution": [],
            },
        )

    window_samples = max(1, round(rate * window))
    window_bytes = window_samples * 2
    max_windows = expected_windows + 2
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
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(rate),
        "-f",
        "s16le",
        "pipe:1",
    ]
    windows: list[dict[str, Any]] = []
    pcm_bytes = 0
    partial_bytes = 0
    truncated = False
    interval_limited = False
    process_error = ""
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=window_bytes * 4,
        )
        assert process.stdout is not None
        assert process.stderr is not None
        for index in range(max_windows):
            window_start = start + index * window
            if window_start >= end:
                interval_limited = True
                break
            raw = _read_exact(process.stdout, window_bytes)
            if not raw:
                break
            pcm_bytes += len(raw)
            if len(raw) < window_bytes:
                partial_bytes = len(raw)
                break
            samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(samples * samples)))
            peak = float(np.max(np.abs(samples)))
            windows.append(
                {
                    "start": round(window_start, 6),
                    "end": round(min(window_start + window, end), 6),
                    "rms": rms,
                    "peak": peak,
                    "bands": _band_energies(samples, rate),
                }
            )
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

    rms_values = [item["rms"] for item in windows]
    peak_values = [item["peak"] for item in windows]
    band_average = {
        name: float(sum(item["bands"][name] for item in windows) / len(windows)) if windows else None
        for name, _, _ in BANDS
    }
    events: list[dict[str, Any]] = []
    events.extend(
        _merge_windows(windows, lambda item: item["rms"] <= silence, "silence")
    )
    events.extend(
        _merge_windows(
            windows,
            lambda item: silence < item["rms"] <= quiet,
            "low_activity",
        )
    )
    previous: float | None = None
    for item in windows:
        current = item["rms"]
        if (
            previous is not None
            and previous <= quiet
            and current >= loud
            and current >= previous * ratio
        ):
            events.append(
                {
                    "type": "quiet_to_loud",
                    "start": item["start"],
                    "end": item["end"],
                    "from_rms": previous,
                    "to_rms": current,
                }
            )
        previous = current
    if windows:
        loudest = max(windows, key=lambda item: item["rms"])
        events.append(
            {
                "type": "peak",
                "start": loudest["start"],
                "end": loudest["end"],
                "rms": loudest["rms"],
                "amplitude_peak": loudest["peak"],
            }
        )
    events.sort(key=lambda item: (item["start"], item["type"]))

    measurements: dict[str, Any] = {
        "windows_analyzed": len(windows),
        "expected_windows": expected_windows,
        "samples_analyzed": len(windows) * window_samples,
        "pcm_bytes_read": pcm_bytes,
        "window_bytes": window_bytes,
        "max_windows": max_windows,
        "mean_rms": float(sum(rms_values) / len(rms_values)) if rms_values else None,
        "peak_amplitude": max(peak_values) if peak_values else None,
        "min_rms": min(rms_values) if rms_values else None,
        "max_rms": max(rms_values) if rms_values else None,
        "band_energy": band_average,
        "silence_seconds": sum(item["end"] - item["start"] for item in events if item["type"] == "silence"),
        "low_activity_seconds": sum(
            item["end"] - item["start"] for item in events if item["type"] == "low_activity"
        ),
        "temporal_distribution": _temporal_distribution(windows, start, end),
        "windows": windows,
    }
    errors: list[str] = []
    status = EvidenceStatus.OK
    if process_error:
        errors.append(process_error)
        status = EvidenceStatus.FAILED
    elif partial_bytes:
        errors.append(f"ignored partial final audio window of {partial_bytes} bytes")
        status = EvidenceStatus.DEGRADED
    elif truncated:
        errors.append(f"audio window limit reached at {max_windows} windows")
        status = EvidenceStatus.DEGRADED
    elif not windows:
        errors.append("no complete audio windows in the bounded interval")
        status = EvidenceStatus.DEGRADED
    return result(status, measurements, events, errors)
