"""Focused Phase 7 isolated audio/visual integration tests."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import audio_evidence  # noqa: E402
import audio_visual_integration as avi  # noqa: E402
import cinematic_grade  # noqa: E402
import media_probe  # noqa: E402
import postclip_engine as engine  # noqa: E402
import storage  # noqa: E402
from evidence import EvidenceStatus, EvidenceType  # noqa: E402


TEMP_DIR = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="phase7-tests-"))
TONE = TEMP_DIR / "tone.mp4"
LONG_TONE = TEMP_DIR / "tone_long.mp4"
SILENT = TEMP_DIR / "silent.mp4"
NO_AUDIO = TEMP_DIR / "no_audio.mp4"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_tone(path: Path, duration: float = 3.0) -> None:
    command = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x606060:s=240x426:r=15:d={duration}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
        "-c:a", "aac", "-pix_fmt", "yuv420p", "-shortest", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)


def make_silent(path: Path, duration: float = 3.0) -> None:
    command = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x606060:s=240x426:r=15:d={duration}",
        "-f", "lavfi", "-i", f"anullsrc=channel_layout=mono:sample_rate=44100:d={duration}",
        "-map", "0:v", "-map", "1:a", "-c:v", "libx264",
        "-c:a", "aac", "-pix_fmt", "yuv420p", "-shortest", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)


def make_no_audio(path: Path, duration: float = 3.0) -> None:
    command = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x606060:s=240x426:r=15:d={duration}",
        "-map", "0:v", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)


def make_plan(source: Path, name: str | None = None) -> engine.EditPlan:
    return engine.new_plan(engine.describe_source(source), name=name or f"p7_{uuid.uuid4().hex[:8]}")


def graded_plan(source: Path, name: str | None = None) -> engine.EditPlan:
    plan = make_plan(source, name)
    stats = cinematic_grade.analyze_clip(source, samples=4)
    grade = cinematic_grade.decide_grading(stats, profile="natural")
    assert grade.enabled and not grade.rejected
    return cinematic_grade.apply_to_plan(plan, grade)


def make_summary(
    duration: float,
    rms_values: list[float],
    status: str = EvidenceStatus.OK.value,
    events: tuple[avi.AudioEvent, ...] = (),
) -> avi.AudioSummary:
    window = audio_evidence.WINDOW_SECONDS
    windows = tuple(
        {
            "start": round(index * window, 6),
            "end": round(min((index + 1) * window, duration), 6),
            "rms": float(value),
            "peak": float(value) * 1.2,
            "bands": {"low": float(value), "mid": float(value), "high": float(value)},
        }
        for index, value in enumerate(rms_values)
        if index * window < duration
    )
    mean = sum(float(item["rms"]) for item in windows) / len(windows) if windows else None
    return avi.AudioSummary(
        source=str(TONE.resolve()), source_sha256="0" * 64,
        duration=float(duration), status=status,
        sample_rate=audio_evidence.SAMPLE_RATE, window_seconds=window,
        windows=windows, events=events,
        mean_rms=round(mean, 6) if mean is not None else None,
        peak_rms=round(max(float(item["rms"]) for item in windows), 6) if windows else None,
        peak_amplitude=round(max(float(item["peak"]) for item in windows), 6) if windows else None,
        band_energy={"low": mean, "mid": mean, "high": mean} if mean is not None else {},
        silence_seconds=0.0, low_activity_seconds=0.0,
        pcm_bytes_read=sum(len(str(item)) for item in windows),
        elapsed_seconds=0.01, record_ids=("synthetic-audio-record",), notes=(),
    )


def make_event(
    index: int, event_type: str, start: float, end: float, confidence: float = 0.7,
) -> avi.AudioEvent:
    return avi.AudioEvent(
        id=f"audio-{index:03d}", type=event_type, start=start, end=end,
        confidence=confidence, sources=("audio_windows", "evidence_record"),
        values={"rms": 0.1},
    )


def make_context(
    operations: tuple[avi.VisualOperation, ...] = (),
    spans: tuple[avi.ProtectedSpan, ...] = (),
    duration: float = 3.0,
    fps: float = 15.0,
) -> avi.VisualContext:
    return avi.VisualContext(
        source_duration=float(duration), timeline_duration=float(duration),
        fps=float(fps), width=240, height=426,
        operations=operations, protected_spans=spans, notes=(),
    )


def make_op(
    index: int, operation: str, start: float = 0.0, end: float = 3.0,
    enabled: bool = True, confidence: float = 0.8,
) -> avi.VisualOperation:
    return avi.VisualOperation(
        id=f"visual-{index:03d}-{operation}", operation=operation,
        start=start, end=end, enabled=enabled, confidence=confidence,
        phase="phase5", reasons=("test operation",),
    )


def make_span(
    index: int, kind: str, start: float, end: float,
    source: str = "explicit", text: str = "",
) -> avi.ProtectedSpan:
    return avi.ProtectedSpan(
        id=f"span-{index:03d}", kind=kind, start=start, end=end,
        source=source, text=text,
    )


def valid_sync(plan: engine.EditPlan, summary: avi.AudioSummary,
               context: avi.VisualContext, beats: tuple[avi.BeatCandidate, ...] = ()):
    return avi.validate_sync(plan, summary, context, beats)


class Phase7AudioEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        make_tone(TONE)
        make_tone(LONG_TONE, duration=8.0)
        make_silent(SILENT)
        make_no_audio(NO_AUDIO)

    def test_temp_root_is_on_b_drive(self) -> None:
        self.assertTrue(str(TEMP_DIR).lower().startswith("b:\\"))

    def test_default_off_profile_skips_all_audio_analysis(self) -> None:
        plan = graded_plan(TONE, "p7_off")
        with mock.patch.object(audio_evidence, "extract_audio_evidence",
                               side_effect=AssertionError("audio analysis must be skipped")):
            decision = avi.decide_for_plan(plan)
        self.assertEqual(decision.audio_status, "disabled")
        self.assertFalse(decision.enabled)
        self.assertIs(decision.evidence.get("analysis_performed"), False)
        self.assertEqual(decision.evidence.get("pcm_bytes_read"), 0)

    def test_collect_audio_records_measures_bounded_windows(self) -> None:
        plan = make_plan(TONE, "p7_collect")
        records, reused = avi.collect_audio_records(plan)
        self.assertFalse(reused)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.evidence_type, EvidenceType.AUDIO.value)
        self.assertEqual(record.status, EvidenceStatus.OK.value)
        windows = record.measurements["windows"]
        self.assertGreater(len(windows), 0)
        self.assertLessEqual(len(windows), 13)
        self.assertGreater(int(record.measurements["pcm_bytes_read"]), 0)
        self.assertLessEqual(windows[-1]["end"], record.core_end + 1e-6)

    def test_record_cache_reuse_avoids_reanalysis(self) -> None:
        plan = make_plan(TONE, "p7_reuse")
        records, _ = avi.collect_audio_records(plan)
        with mock.patch.object(audio_evidence, "extract_audio_evidence",
                               side_effect=AssertionError("cached records must be reused")):
            reused_records, reused = avi.collect_audio_records(plan, cache=records)
        self.assertTrue(reused)
        self.assertEqual([item.record_id for item in reused_records],
                         [item.record_id for item in records])

    def test_summarize_audio_reports_measured_levels_and_source_hash(self) -> None:
        plan = make_plan(TONE, "p7_levels")
        records, _ = avi.collect_audio_records(plan)
        summary = avi.summarize_audio(plan, records)
        self.assertEqual(summary.status, EvidenceStatus.OK.value)
        self.assertGreater(summary.mean_rms or 0.0, 0.0)
        self.assertGreater(summary.peak_amplitude or 0.0, 0.0)
        self.assertEqual(summary.source_sha256, sha256(TONE))
        self.assertEqual(avi.validate_audio_summary(summary), ())

    def test_no_audio_is_measured_not_imputed(self) -> None:
        plan = graded_plan(NO_AUDIO, "p7_no_audio")
        decision = avi.decide_for_plan(plan, profile="conservative")
        self.assertEqual(decision.audio_status, EvidenceStatus.NO_AUDIO.value)
        self.assertTrue(decision.enabled)
        self.assertTrue(decision.directives)
        self.assertTrue(all(item.action == "retain" for item in decision.directives))
        self.assertIn("audio absence was measured", decision.reasons[0])

    def test_silence_is_measured_and_blocks_visual_timing(self) -> None:
        plan = graded_plan(SILENT, "p7_silence")
        decision = avi.decide_for_plan(plan, profile="conservative")
        self.assertEqual(decision.audio_status, EvidenceStatus.OK.value)
        self.assertGreater(decision.analysis["silence_seconds"], 2.0)
        self.assertTrue(any("silent" in reason or "low activity" in reason
                            for reason in decision.reasons))
        self.assertTrue(all(item.action == "retain" for item in decision.directives))

    def test_degraded_evidence_disables_coordination(self) -> None:
        plan = make_plan(TONE, "p7_degraded")
        context = make_context((make_op(1, "grading"),))
        summary = make_summary(3.0, [0.1] * 12, status=EvidenceStatus.DEGRADED.value)
        decision = avi.decide_integration(
            summary, context, "conservative", valid_sync(plan, summary, context)
        )
        self.assertFalse(decision.enabled)
        self.assertTrue(any("degraded" in reason for reason in decision.reasons))

    def test_loud_transition_supports_transient_intent_only(self) -> None:
        plan = make_plan(TONE, "p7_loud")
        summary = make_summary(
            3.0, [0.02] * 12,
            events=(make_event(1, "quiet_to_loud", 1.0, 1.25),),
        )
        summary = replace(summary, silence_seconds=0.0, low_activity_seconds=0.0)
        context = make_context((make_op(1, "effects"),))
        decision = avi.decide_integration(
            summary, context, "conservative", valid_sync(plan, summary, context)
        )
        core = decision.core_audio_sync()
        self.assertTrue(core.enabled)
        self.assertEqual(core.mode, "transient")
        self.assertEqual(core.offset, 0.0)
        self.assertEqual(core.max_shift, 0.0)

    def test_loud_observation_is_not_an_invented_impact(self) -> None:
        plan = make_plan(TONE, "p7_impact")
        summary = make_summary(
            3.0, [0.02] * 12,
            events=(make_event(1, "quiet_to_loud", 1.0, 1.25),),
        )
        summary = replace(summary, silence_seconds=0.0, low_activity_seconds=0.0)
        context = make_context((make_op(1, "grading"),))
        decision = avi.decide_integration(
            summary, context, "conservative", valid_sync(plan, summary, context)
        )
        self.assertIn("a loud sound is not proof of an impact", decision.provenance["uncertain"])
        self.assertEqual({item.operation for item in decision.directives}, {"grading"})

    def test_invalid_summary_is_rejected_without_edit(self) -> None:
        plan = make_plan(TONE, "p7_invalid_summary")
        summary = replace(make_summary(3.0, [0.1] * 12), status="not_a_status")
        context = make_context((make_op(1, "grading"),))
        decision = avi.decide_integration(summary, context, "conservative")
        self.assertTrue(decision.rejected)
        self.assertFalse(decision.enabled)
        self.assertEqual(decision.directives, ())

    def test_word_timestamps_are_parsed_without_caption_changes(self) -> None:
        spans = avi.parse_protected_spans(words=[
            {"text": "नमस्ते", "start": 0.25, "end": 0.75},
            {"text": "world", "start": 0.8, "end": 1.1},
        ])
        self.assertEqual([item.kind for item in spans], ["word", "word"])
        self.assertEqual(spans[0].text, "नमस्ते")
        self.assertEqual(spans[0].source, "word_timestamps")
        with self.assertRaises(avi.DecisionError):
            avi.parse_protected_spans(words=[{"text": "bad", "start": 1.0, "end": 0.5}])


class Phase7DecisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        make_tone(TONE) if not TONE.exists() else None

    def test_context_reads_phase2_grade_without_mutation(self) -> None:
        plan = graded_plan(TONE, "p7_phase2")
        before = plan.to_json()
        context = avi.context_from_plan(plan)
        self.assertEqual(plan.to_json(), before)
        grading = [item for item in context.operations if item.operation == "grading"]
        self.assertEqual(len(grading), 1)
        self.assertTrue(grading[0].enabled)
        self.assertEqual(grading[0].phase, "phase2")

    def test_context_reads_core_effects_and_transitions(self) -> None:
        plan = make_plan(TONE, "p7_core_ops")
        effect = engine.EventEffect("effect-1", 0.5, 1.0, kind="impact", enabled=True)
        transition = engine.TransitionDecision("transition-1", 1.5, duration=0.25, enabled=True)
        plan = replace(
            plan,
            decisions=replace(plan.decisions, effects=(effect,), transitions=(transition,)),
        )
        context = avi.context_from_plan(plan)
        self.assertTrue(any(item.operation == "effects" for item in context.operations))
        self.assertTrue(any(item.operation == "transitions" for item in context.operations))

    def test_explicit_layout_spans_are_retained_in_context(self) -> None:
        plan = make_plan(TONE, "p7_layout")
        spans = (
            make_span(1, "subtitle", 0.2, 0.8),
            make_span(2, "facecam", 0.0, 3.0),
            make_span(3, "gameplay", 0.0, 3.0),
        )
        context = avi.context_from_plan(plan, protected_spans=spans)
        self.assertEqual(context.protected_spans, spans)
        self.assertTrue(any("facecam" in note for note in context.notes))
        self.assertTrue(any("gameplay" in note for note in context.notes))

    def test_duplicate_operation_ids_are_rejected(self) -> None:
        operation = make_op(1, "grading")
        context = make_context((operation, replace(operation)))
        self.assertTrue(avi.validate_visual_context(context))

    def test_reliable_repeated_onsets_are_detected(self) -> None:
        values = [0.18 if index % 4 == 0 else 0.05 for index in range(32)]
        summary = make_summary(8.0, values)
        beats = avi.detect_beats(summary)
        self.assertGreaterEqual(len(beats), 4)
        self.assertTrue(all(item.reliable for item in beats))
        self.assertLessEqual(max(item.confidence for item in beats), 0.85)

    def test_irregular_rhythm_is_rejected(self) -> None:
        values = [0.05] * 32
        for index in (0, 5, 7, 16, 29):
            values[index] = 0.18
        summary = make_summary(8.0, values)
        self.assertEqual(avi.detect_beats(summary), ())

    def test_speech_syllables_are_not_forced_at_beats(self) -> None:
        values = [0.18 if index % 2 == 0 else 0.05 for index in range(32)]
        summary = make_summary(8.0, values)
        spans = tuple(
            make_span(index + 1, "word", index * 0.5, index * 0.5 + 0.25,
                      source="word_timestamps", text="word")
            for index in range(16)
        )
        self.assertEqual(avi.detect_beats(summary, spans), ())

    def test_rhythm_profile_without_beats_never_forces_an_edit(self) -> None:
        plan = make_plan(TONE, "p7_no_beats")
        summary = make_summary(3.0, [0.1] * 12)
        context = make_context((make_op(1, "motion"),))
        decision = avi.decide_integration(
            summary, context, "rhythm", valid_sync(plan, summary, context)
        )
        self.assertEqual(decision.beats, ())
        self.assertTrue(any("no reliable beat grid" in reason for reason in decision.reasons))
        self.assertEqual(decision.core_audio_sync().mode, "none")

    def test_reliable_beats_enable_beat_intent_without_shift(self) -> None:
        plan = make_plan(LONG_TONE, "p7_beats")
        values = [0.18 if index % 4 == 0 else 0.05 for index in range(32)]
        summary = make_summary(8.0, values)
        context = make_context((make_op(1, "motion", end=8.0),), duration=8.0)
        beats = avi.detect_beats(summary, context.protected_spans)
        decision = avi.decide_integration(summary, context, "rhythm", valid_sync(plan, summary, context, beats))
        core = decision.core_audio_sync()
        self.assertTrue(core.enabled)
        self.assertEqual(core.mode, "beat")
        self.assertEqual(core.offset, 0.0)
        self.assertEqual(core.max_shift, 0.0)

    def test_speech_safe_profile_protects_word_overlap(self) -> None:
        plan = make_plan(TONE, "p7_speech")
        summary = make_summary(3.0, [0.1] * 12)
        spans = (make_span(1, "word", 0.5, 1.5, source="word_timestamps", text="hello"),)
        context = make_context((make_op(1, "motion"),), spans)
        decision = avi.decide_integration(
            summary, context, "speech_safe", valid_sync(plan, summary, context)
        )
        motion = [item for item in decision.directives if item.operation == "motion"]
        self.assertEqual([item.action for item in motion], ["protect"])
        self.assertFalse(decision.render_gate()["motion"])
        self.assertEqual(decision.core_audio_sync().mode, "voice")

    def test_layout_operations_are_retained_unchanged(self) -> None:
        plan = make_plan(TONE, "p7_layout_retain")
        summary = make_summary(3.0, [0.1] * 12)
        operations = (
            make_op(1, "subtitles"), make_op(2, "facecam"), make_op(3, "gameplay"),
        )
        context = make_context(operations)
        decision = avi.decide_integration(
            summary, context, "conservative", valid_sync(plan, summary, context)
        )
        self.assertEqual({item.action for item in decision.directives}, {"retain"})

    def test_protect_directive_wins_in_explicit_render_gate(self) -> None:
        directives = (
            avi.IntegrationDirective("directive-001", "motion", "allow", 0.0, 1.0, 0.8,
                                     ("audio_windows",), ("allow",)),
            avi.IntegrationDirective("directive-002", "motion", "protect", 0.5, 1.5, 0.9,
                                     ("explicit_protected_span",), ("protect",)),
        )
        decision = replace(
            avi.decide_integration(
                make_summary(3.0, [0.1] * 12),
                make_context((make_op(1, "grading"),)), "off"
            ),
            enabled=True, directives=directives,
        )
        self.assertFalse(decision.render_gate()["motion"])

    def test_trimmed_plan_is_rejected_before_render(self) -> None:
        plan = make_plan(TONE, "p7_trimmed")
        segment = replace(plan.timeline[0], end=2.0)
        plan = replace(
            plan,
            timeline=(segment,),
            output=replace(plan.output, timeline_duration=2.0, preserve_duration=False, trim=True),
        )
        summary = make_summary(2.0, [0.1] * 12)
        context = make_context((make_op(1, "grading"),), duration=2.0)
        checks = valid_sync(plan, summary, context)
        self.assertTrue(any(item.name == "full_timeline" and not item.valid for item in checks))
        decision = avi.decide_integration(summary, context, "conservative", checks)
        self.assertTrue(decision.rejected)

    def test_operation_outside_timeline_is_rejected(self) -> None:
        plan = make_plan(TONE, "p7_outside")
        summary = make_summary(3.0, [0.1] * 12)
        context = make_context((make_op(1, "motion", end=4.0),))
        checks = valid_sync(plan, summary, context)
        self.assertTrue(any(item.name == "visual_boundaries" and not item.valid for item in checks))
        decision = avi.decide_integration(summary, context, "conservative", checks)
        self.assertTrue(decision.rejected)

    def test_enabled_speed_ramp_is_rejected(self) -> None:
        plan = make_plan(TONE, "p7_speed")
        ramp = engine.SpeedRamp("ramp-1", 0.5, 1.5, factor=2.0, enabled=True)
        plan = replace(plan, decisions=replace(plan.decisions, speed=(ramp,)))
        summary = make_summary(3.0, [0.1] * 12)
        context = make_context((make_op(1, "grading"),))
        checks = valid_sync(plan, summary, context)
        self.assertTrue(any(item.name == "plan" and not item.valid for item in checks))
        decision = avi.decide_integration(summary, context, "conservative", checks)
        self.assertTrue(decision.rejected)

    def test_low_frame_rate_is_rejected(self) -> None:
        plan = make_plan(TONE, "p7_lowfps")
        summary = make_summary(3.0, [0.1] * 12)
        context = make_context((make_op(1, "grading"),), fps=5.0)
        checks = valid_sync(plan, summary, context)
        self.assertTrue(any(item.name == "frame_rate" and not item.valid for item in checks))

    def test_sync_intent_never_shifts_or_stretches_audio(self) -> None:
        plan = make_plan(TONE, "p7_noshift")
        summary = make_summary(3.0, [0.1] * 12)
        context = make_context((make_op(1, "grading"),))
        checks = valid_sync(plan, summary, context)
        offset = [item for item in checks if item.name == "audio_video_offset"][0]
        self.assertEqual(offset.measured["offset_seconds"], 0.0)
        self.assertEqual(offset.measured["max_shift_seconds"], 0.0)
        decision = avi.decide_integration(summary, context, "conservative", checks)
        core = decision.core_audio_sync()
        self.assertEqual(core.offset, 0.0)
        self.assertEqual(core.max_shift, 0.0)


class Phase7BoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not TONE.exists():
            make_tone(TONE)
        if not LONG_TONE.exists():
            make_tone(LONG_TONE, duration=8.0)

    def test_apply_to_plan_preserves_prior_metadata(self) -> None:
        plan = graded_plan(TONE, "p7_apply")
        before_grade = plan.decisions.color_grade
        before_metadata = dict(plan.metadata)
        decision = avi.decide_for_plan(plan, profile="conservative")
        updated = avi.apply_to_plan(plan, decision)
        self.assertEqual(updated.decisions.color_grade, before_grade)
        for key, value in before_metadata.items():
            self.assertEqual(updated.metadata[key], value)
        self.assertIn(avi.INTEGRATION_KEY, updated.metadata)

    def test_decision_from_plan_detects_tampering(self) -> None:
        plan = graded_plan(TONE, "p7_tamper")
        decision = avi.decide_for_plan(plan, profile="conservative")
        updated = avi.apply_to_plan(plan, decision)
        tampered = replace(
            updated,
            decisions=replace(
                updated.decisions,
                audio_sync=engine.AudioSyncDecision(
                    enabled=True, mode="beat", sensitivity=0.5,
                    offset=0.0, max_shift=0.0, source="clip_audio",
                ),
            ),
        )
        with self.assertRaises(avi.DecisionError):
            avi.decision_from_plan(tampered)

    def test_prepare_render_is_a_boundary_without_ffmpeg(self) -> None:
        plan = graded_plan(TONE, "p7_prepare")
        decision = avi.decide_for_plan(plan, profile="conservative")
        updated = avi.apply_to_plan(plan, decision)
        data_root = TEMP_DIR / "prepare_data"
        with mock.patch.object(avi.subprocess, "run",
                               side_effect=AssertionError("prepare_render must not run FFmpeg")):
            intent = avi.prepare_render(updated, data_root=data_root)
        self.assertTrue(Path(intent.output_path).resolve().is_relative_to(storage.PROJECT_ROOT))
        self.assertTrue(intent.effects_enabled)
        self.assertFalse(Path(intent.output_path).exists())

    def test_prepare_render_refuses_disabled_and_rejected_decisions(self) -> None:
        plan = graded_plan(TONE, "p7_refuse")
        off = avi.decide_for_plan(plan)
        with self.assertRaises(avi.DecisionError):
            avi.prepare_render(plan, off, data_root=TEMP_DIR / "refuse_data")
        rejected = replace(off, rejected=True)
        with self.assertRaises(avi.DecisionError):
            avi.prepare_render(plan, rejected, data_root=TEMP_DIR / "refuse_data")

    def test_source_outside_b_is_rejected(self) -> None:
        plan = graded_plan(TONE, "p7_hostile")
        hostile = replace(plan.source, path=r"C:\Windows\win.ini")
        hostile_plan = replace(plan, source=hostile)
        with self.assertRaises(avi.DecisionError):
            avi.decide_for_plan(hostile_plan)

    def test_render_failure_removes_partial_artifact(self) -> None:
        plan = graded_plan(TONE, "p7_failure")
        decision = avi.decide_for_plan(plan, profile="conservative")
        updated = avi.apply_to_plan(plan, decision)
        output_name = f"p7_failure_{uuid.uuid4().hex[:8]}"
        data_root = TEMP_DIR / "failure_data"
        real_run = avi.subprocess.run

        def fake_run(args, *args_after, **kwargs):
            if any(str(part) == "-filter_complex" for part in args):
                return subprocess.CompletedProcess(args, 1, "", "forced encoder failure")
            return real_run(args, *args_after, **kwargs)

        with mock.patch.object(avi.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(avi.RenderError):
                avi.render_integration(
                    updated, output_name=output_name, data_root=data_root, timeout=60
                )
        output_dir = engine.output_root(data_root)
        partials = list(output_dir.glob(f".{output_name}.*.partial.mp4"))
        self.assertEqual(partials, [])
        self.assertFalse((output_dir / f"{output_name}.mp4").exists())

    def test_explicit_render_preserves_source_and_validates_output(self) -> None:
        plan = graded_plan(TONE, "p7_render")
        source_hash = sha256(TONE)
        decision = avi.decide_for_plan(plan, profile="conservative")
        updated = avi.apply_to_plan(plan, decision)
        output_name = f"p7_render_{uuid.uuid4().hex[:8]}"
        data_root = TEMP_DIR / "render_data"
        result = avi.render_integration(
            updated, output_name=output_name, data_root=data_root, timeout=120
        )
        output = Path(result["output_path"])
        self.assertEqual(sha256(TONE), source_hash)
        self.assertTrue(output.is_file())
        self.assertTrue(output.resolve().is_relative_to(storage.PROJECT_ROOT))
        info = media_probe.probe_media(output, timeout=30)
        self.assertTrue(info.has_video)
        self.assertTrue(info.has_audio)
        self.assertEqual((info.video_width, info.video_height), (240, 426))
        self.assertLess(abs(info.duration - 3.0), 0.2)
        self.assertTrue(result["full_decode_ok"])
        self.assertEqual(result["probe_checks"], [])
        output_dir = engine.output_root(data_root)
        self.assertEqual(list(output_dir.glob(f".{output_name}.*.partial.mp4")), [])


if __name__ == "__main__":
    unittest.main()
