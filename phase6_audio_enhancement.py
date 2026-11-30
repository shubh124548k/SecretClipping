"""Conservative, measured audio enhancement for the production export path.

Phase 6 is intentionally narrow: no new dependency, no cloud service, no tempo or
sync changes. The module measures the exact export window with bundled FFmpeg,
selects a bounded filter chain, and returns JSON-serializable evidence.
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
import shutil
import subprocess
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
KEYS = (
    "audio_enhance",
    "audio_profile",
    "audio_target_lufs",
    "audio_noise_reduction",
)
PROFILES = ("auto", "clean", "speech", "noisy", "clipped", "quiet", "varying", "loud", "off")
TARGET_LRA = 11.0
TARGET_TP = -1.5
LIMIT = 0.95
_ANALYSIS_CACHE = OrderedDict()
_ANALYSIS_LOCK = threading.Lock()
_ANALYSIS_CACHE_MAX = 128


def binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    bundled = ROOT / "ffmpeg" / "bin" / (name + ".exe")
    return str(bundled) if bundled.is_file() else name


def _number(value: Any, default: float, low: float, high: float, label: str) -> float:
    if value is None or value == "":
        return float(default)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Check {label}.") from exc
    if not math.isfinite(number) or not low <= number <= high:
        raise ValueError(f"Check {label}.")
    return number


def _boolean(value: Any, label: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "0", "off", "no"):
            return False
        if text in ("true", "1", "on", "yes"):
            return True
    raise ValueError(f"Check {label}.")


def settings(body: Mapping[str, Any] | None) -> dict[str, Any]:
    body = body or {}
    enabled = _boolean(body.get("audio_enhance", True), "audio enhancement")
    profile = str(body.get("audio_profile", "auto") or "auto").strip().lower()
    if profile not in PROFILES:
        raise ValueError("Choose a supported audio profile.")
    return {
        "enabled": enabled and profile != "off",
        "profile": profile,
        "target_lufs": _number(body.get("audio_target_lufs"), -16.0, -20.0, -14.0, "audio loudness target"),
        "noise_reduction_max": _number(body.get("audio_noise_reduction"), 12.0, 0.0, 20.0, "audio noise reduction"),
    }


def _run(command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=timeout, stdin=subprocess.DEVNULL,
    )


def _loudnorm_json(stderr: str) -> dict[str, Any]:
    blocks = re.findall(r"\{\s*\"input_i\".*?\}", stderr, re.S)
    if not blocks:
        return {}
    try:
        raw = json.loads(blocks[-1])
    except ValueError:
        return {}
    out: dict[str, Any] = {}
    for key, value in raw.items():
        try:
            out[key] = float(value)
        except (TypeError, ValueError):
            out[key] = value
    return out


def _astats(stderr: str) -> dict[str, float]:
    patterns = {
        "peak_db": r"Peak level dB:\s*(-?[\d.]+|-inf)",
        "rms_db": r"RMS level dB:\s*(-?[\d.]+|-inf)",
        "noise_floor_db": r"Noise floor dB:\s*(-?[\d.]+|-inf)",
        "flat_factor": r"Flat factor:\s*([\d.eE+-]+)",
        "peak_count": r"Peak count:\s*([\d.]+)",
    }
    out: dict[str, float] = {}
    for key, pattern in patterns.items():
        found = re.findall(pattern, stderr)
        if not found:
            continue
        text = found[-1]
        if text in ("-inf", "inf"):
            continue
        try:
            out[key] = float(text)
        except ValueError:
            continue
    return out


def _time_args(start: float | None, end: float | None) -> list[str]:
    args: list[str] = []
    if start is not None:
        args += ["-ss", str(start)]
    if end is not None and start is not None and end > start:
        args += ["-t", str(end - start)]
    elif end is not None and start is None:
        args += ["-t", str(end)]
    return args


def _analysis_key(
    path: Path,
    start: float | None,
    end: float | None,
    timeout: float,
    target_lufs: float,
    prefix: str,
) -> tuple:
    path = Path(path)
    try:
        stat = path.stat()
        source_sig = (os.fspath(path.resolve()), stat.st_size, stat.st_mtime_ns,
                      stat.st_ctime_ns, stat.st_ino)
    except OSError:
        source_sig = (os.fspath(path), None, None, None, None)
    binary_path = binary("ffmpeg")
    try:
        binary_stat = Path(binary_path).stat()
        binary_sig = (os.fspath(Path(binary_path).resolve()), binary_stat.st_size,
                      binary_stat.st_mtime_ns, binary_stat.st_ctime_ns)
    except OSError:
        binary_sig = (binary_path, None, None, None)
    return (source_sig, binary_sig, start, end, timeout, target_lufs, prefix)


def analyze(
    path: Path,
    start: float | None = None,
    end: float | None = None,
    timeout: float = 120.0,
    target_lufs: float = -16.0,
    prefix: str = "",
) -> dict[str, Any]:
    """One audio-only pass: astats sees source, loudnorm measures the same signal.

    The window is selected with input-side -ss/-t (the same way the export path
    selects it), so no absolute atrim is applied here — combining both would
    remove the window entirely.
    """
    key = _analysis_key(path, start, end, timeout, target_lufs, prefix)
    with _ANALYSIS_LOCK:
        cached = _ANALYSIS_CACHE.get(key)
        if cached is not None:
            _ANALYSIS_CACHE.move_to_end(key)
            return copy.deepcopy(cached)
    af = (prefix + "," if prefix else "") + (
        f"astats=metadata=1:reset=0,"
        f"loudnorm=I={target_lufs}:TP={TARGET_TP}:LRA={TARGET_LRA}:print_format=json"
    )
    command = [binary("ffmpeg"), "-hide_banner", "-nostdin", "-v", "info",
               *_time_args(start, end), "-i", str(path), "-vn", "-map", "0:a:0",
               "-af", af, "-f", "null", "-"]
    try:
        result = _run(command, timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)}
    loudnorm = _loudnorm_json(result.stderr)
    if not loudnorm:
        return {"ok": False, "error": (result.stderr or "loudnorm measurement failed")[-900:],
                "returncode": result.returncode}
    stats = _astats(result.stderr)
    measured = {"ok": True, "returncode": result.returncode, "loudnorm": loudnorm, "stats": stats}
    with _ANALYSIS_LOCK:
        _ANALYSIS_CACHE[key] = copy.deepcopy(measured)
        _ANALYSIS_CACHE.move_to_end(key)
        while len(_ANALYSIS_CACHE) > _ANALYSIS_CACHE_MAX:
            _ANALYSIS_CACHE.popitem(last=False)
    return measured


def output_measure(
    path: Path,
    timeout: float = 120.0,
    probe_json: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Measure a rendered clip without modifying it."""
    if probe_json is None:
        command = [binary("ffprobe"), "-v", "error", "-show_streams", "-of", "json", str(path)]
        try:
            probe_result = _run(command, timeout)
            streams = json.loads(probe_result.stdout).get("streams", [])
        except (OSError, ValueError, subprocess.SubprocessError, subprocess.TimeoutExpired) as exc:
            return {"has_audio": False, "error": "ffprobe failed: " + str(exc)[:300]}
    else:
        streams = probe_json.get("streams", [])
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if audio is None:
        return {"has_audio": False}
    measured = analyze(path, timeout=timeout)
    return {
        "has_audio": True,
        "codec": audio.get("codec_name"),
        "sample_rate": audio.get("sample_rate"),
        "channels": audio.get("channels"),
        "channel_layout": audio.get("channel_layout"),
        "duration": audio.get("duration"),
        "start_time": audio.get("start_time"),
        "measurement": measured,
    }


def classify(measured: dict[str, Any], requested: str, stats: dict[str, Any] | None = None) -> str:
    if requested != "auto":
        return requested
    if not measured.get("ok"):
        return "unknown_fallback"
    ln = measured.get("loudnorm", {})
    st = stats if stats is not None else measured.get("stats", {})
    try:
        integrated = float(ln.get("input_i"))
        true_peak = float(ln.get("input_tp"))
        lra = float(ln.get("input_lra"))
    except (TypeError, ValueError):
        return "unknown_fallback"
    sample_peak = st.get("peak_db")
    noise = st.get("noise_floor_db")
    if true_peak > -1.0 or (sample_peak is not None and sample_peak > -0.5):
        return "clipped"
    if noise is not None and noise >= -32.0:
        return "noisy"
    if integrated < -22.0:
        return "quiet"
    if integrated > -10.0:
        return "loud"
    if lra > 10.0:
        return "varying"
    if noise is not None and noise <= -48.0:
        return "clean"
    return "speech"


def _cleanup_chain(profile: str, measured: dict[str, Any], config: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    parts = ["aresample=48000"]
    decisions: dict[str, Any] = {"highpass_hz": None, "denoise": None, "eq": [], "compressor": None}
    stats = measured.get("stats", {}) if measured.get("ok") else {}
    noise = stats.get("noise_floor_db")
    loudnorm = measured.get("loudnorm", {}) if measured.get("ok") else {}
    try:
        true_peak = float(loudnorm.get("input_tp"))
    except (TypeError, ValueError):
        true_peak = -99.0

    if profile != "clean" and profile != "unknown_fallback":
        parts.append("highpass=f=50")
        decisions["highpass_hz"] = 50
        if noise is not None and noise > -48.0:
            nr = int(min(config["noise_reduction_max"], max(3.0, round((noise + 55.0) * 0.45))))
            floor = max(-45.0, min(-28.0, noise - 6.0))
            parts.append(f"afftdn=nr={nr}:nf={floor:.1f}")
            decisions["denoise"] = {"nr": nr, "noise_floor_db": floor}
        parts.append("equalizer=f=250:t=q:w=1:g=-1.2")
        parts.append("equalizer=f=3000:t=q:w=1:g=1.2")
        decisions["eq"] = ["250Hz -1.2dB", "3kHz +1.2dB"]
        if noise is not None and noise > -38.0 or true_peak > -2.0:
            parts.append("equalizer=f=6500:t=q:w=1:g=-1.0")
            decisions["eq"].append("6.5kHz -1.0dB")
        if profile in ("varying", "clipped", "loud"):
            parts.append("acompressor=threshold=-20dB:ratio=1.5:attack=20:release=250:knee=6")
            decisions["compressor"] = "threshold=-20dB:ratio=1.5:attack=20:release=250:knee=6"
    return ",".join(parts), decisions


def _loudnorm_filter(measured: dict[str, Any], target: float) -> tuple[str, dict[str, Any]]:
    data = measured.get("loudnorm", {}) if measured.get("ok") else {}
    evidence: dict[str, Any] = {"mode": "single_pass_dynamic", "measured": False}
    try:
        values = {
            "measured_I": float(data["input_i"]),
            "measured_TP": float(data["input_tp"]),
            "measured_LRA": float(data["input_lra"]),
            "measured_thresh": float(data["input_thresh"]),
            "offset": float(data.get("target_offset", 0.0)),
        }
    except (KeyError, TypeError, ValueError):
        return (
            f"loudnorm=I={target}:TP={TARGET_TP}:LRA={TARGET_LRA}:linear=false",
            evidence,
        )
    if abs(values["offset"]) > 12.0:
        evidence["reason"] = "measured offset exceeds 12 dB; dynamic mode avoids unsafe gain"
        return (
            f"loudnorm=I={target}:TP={TARGET_TP}:LRA={TARGET_LRA}:linear=false",
            evidence,
        )
    chain = (
        f"loudnorm=I={target}:TP={TARGET_TP}:LRA={TARGET_LRA}:"
        f"measured_I={values['measured_I']:.2f}:"
        f"measured_TP={values['measured_TP']:.2f}:"
        f"measured_LRA={values['measured_LRA']:.2f}:"
        f"measured_thresh={values['measured_thresh']:.2f}:"
        f"offset={values['offset']:.2f}:linear=true"
    )
    evidence.update({"mode": "two_pass_linear", "measured": True, "values": values})
    return chain, evidence


def plan(
    body: Mapping[str, Any] | None,
    path: Path,
    start: float,
    end: float,
    has_audio: bool,
    timeout: float | None = None,
) -> dict[str, Any]:
    config = settings(body)
    path = Path(path)
    start_value = 0.0 if start is None else float(start)
    end_value = 0.0 if end is None else float(end)
    duration = max(0.0, end_value - start_value)
    limit = timeout if timeout is not None else max(60.0, min(300.0, duration * 8.0))
    evidence: dict[str, Any] = {
        "enabled": config["enabled"],
        "profile_requested": config["profile"],
        "target_lufs": config["target_lufs"],
        "noise_reduction_max": config["noise_reduction_max"],
        "stream_selection": "primary audio stream 0:a:0",
        "duration_seconds": round(duration, 3),
        "filters": [],
        "skip_reason": None,
    }
    if not config["enabled"]:
        evidence["skip_reason"] = "disabled by request"
        return {"filter": None, "evidence": evidence}
    if not has_audio:
        evidence["skip_reason"] = "source has no audio stream"
        return {"filter": None, "evidence": evidence}

    source = analyze(path, start, end, timeout=limit, target_lufs=config["target_lufs"])
    evidence["source_analysis"] = source
    profile = classify(source, config["profile"])
    evidence["profile_applied"] = profile
    if config["profile"] == "off":
        evidence["skip_reason"] = "profile off"
        return {"filter": None, "evidence": evidence}
    if not source.get("ok") and config["profile"] == "auto":
        profile = "unknown_fallback"
        evidence["profile_applied"] = profile
        evidence["skip_reason"] = "analysis unavailable; conservative fallback"

    cleanup, decisions = _cleanup_chain(profile, source, config)
    evidence["decisions"] = decisions
    evidence["filters"].append({"stage": "cleanup", "filter": cleanup})

    post = analyze(
        path, start, end, timeout=limit, target_lufs=config["target_lufs"], prefix=cleanup
    ) if source.get("ok") else {"ok": False, "error": "source analysis unavailable"}
    evidence["post_cleanup_analysis"] = post
    loudnorm_filter, loud_evidence = _loudnorm_filter(post, config["target_lufs"])
    evidence["loudness"] = loud_evidence
    evidence["filters"].append({"stage": "loudness", "filter": loudnorm_filter})

    limiter = f"alimiter=limit={LIMIT}:attack=5:release=50:level=false"
    evidence["filters"].append({"stage": "peak_protection", "filter": limiter})
    chain = ",".join([cleanup, loudnorm_filter, limiter])
    evidence["filter"] = chain
    evidence["time_preserving"] = True
    evidence["no_dependency_added"] = True
    return {"filter": chain, "evidence": evidence}
