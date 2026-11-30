"""Focused Phase 8 final integration, benchmark and quality-gate tests."""
from __future__ import annotations

import hashlib
import math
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

import action_effects as fx  # noqa: E402
import audio_evidence  # noqa: E402
import audio_visual_integration as avi  # noqa: E402
import cinematic_grade as grade  # noqa: E402
import cinematic_transition as transition  # noqa: E402
import dynamic_motion as motion  # noqa: E402
import media_probe  # noqa: E402
import postclip_engine as engine  # noqa: E402
import postclip_final_integration as phase8  # noqa: E402
import professional_finishing as finishing  # noqa: E402
import storage  # noqa: E402
from evidence import EvidenceStatus  # noqa: E402

FFMPEG = shutil.which("ffmpeg") is not None
REAL_RUN = subprocess.run
TEMP_DIR = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="phase8-tests-"))
TONE = TEMP_DIR / "tone.mp4"
HORIZONTAL = TEMP_DIR / "horizontal.mp4"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_media(path: Path, duration: float = 4.0, width: int = 240,
               height: int = 426, audio: bool = True) -> None:
    command = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=0x606060:s={width}x{height}:r=15:d={duration}",
    ]
    if audio:
        command += [
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-shortest",
        ]
    else:
        command += ["-map", "0:v"]
    command += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=180)


def make_plan(source: Path, name: str | None = None, split: bool = False) -> engine.EditPlan:
    plan = engine.new_plan(engine.describe_source(source), name=name or f"p8_{uuid.uuid4().hex[:8]}")
    if not split:
        return plan
    half = round(plan.source.duration / 2.0, 6)
    first = replace(plan.timeline[0], id="first", start=0.0, end=half,
                    source_start=0.0, source_end=half, label="first")
    second = engine.TimelineSegment("second", half, plan.source.duration,
                                    half, plan.source.duration, "second")
    return replace(plan, timeline=(first, second))


def with_grade(plan: engine.EditPlan, source: Path) -> engine.EditPlan:
    stats = grade.analyze_clip(source, samples=4)
    decision = grade.decide_grading(stats, profile="natural")
    assert decision.enabled and not decision.rejected
    return grade.apply_to_plan(plan, decision)


def with_motion(plan: engine.EditPlan) -> engine.EditPlan:
    decision = motion.MotionDecision(
        profile="auto", kind="zoom_in", easing="ease_in_out", enabled=True, rejected=False,
        duration=plan.source.duration, fps=plan.render.fps, width=plan.render.width,
        height=plan.render.height, start=0.0, end=plan.source.duration,
        scale_start=1.0, scale_end=1.03, x_start=0.5, x_end=0.5, y_start=0.5, y_end=0.5,
        intensity=0.4, safe_margin_x=0.003, safe_margin_y=0.003,
        reasons=("phase8 test",), analysis={"samples": 8},
    )
    assert motion.validate_motion_decision(decision) == ()
    return motion.apply_to_plan(plan, decision)


def with_finishing(plan: engine.EditPlan, source: Path) -> engine.EditPlan:
    stats = finishing.analyze_clip(source, samples=6)
    adjustment = finishing.FinishingAdjustment(
        id="finishing-1-sharpen", kind="sharpen", intensity=0.3,
        parameters={"radius": 2, "amount": 0.05, "threshold": 8.0},
    )
    decision = finishing.FinishingDecision(
        id="finishing-1", profile="cinematic", enabled=True, rejected=False,
        source_duration=stats.duration, timeline_duration=stats.duration,
        fps=stats.fps, width=stats.width, height=stats.height,
        adjustments=(adjustment,), reasons=("phase8 test",),
        analysis=stats.to_dict(), evidence={"stats": stats.to_dict()}, provenance={},
    )
    assert finishing.validate_finishing_decision(decision) == ()
    return finishing.apply_to_plan(plan, decision)


def with_transition(plan: engine.EditPlan) -> engine.EditPlan:
    half = round(plan.source.duration / 2.0, 6)
    decision = transition.TransitionDecision(
        id="transition-1", profile="dissolve", kind="dissolve", direction="right",
        easing="ease_in_out", enabled=True, rejected=False, duration=0.40,
        fps=plan.render.fps, width=plan.render.width, height=plan.render.height,
        source_duration=plan.source.duration, timeline_duration=plan.source.duration,
        boundary=half, source_boundary=half, start=half - 0.20, end=half + 0.20,
        window=1.0, intensity=0.5, xfade="dissolve",
        reasons=("phase8 test",), analysis={"boundary": half},
    )
    assert transition.validate_transition_decision(decision) == ()
    return transition.apply_to_plan(plan, decision)


def with_effects(plan: engine.EditPlan) -> engine.EditPlan:
    spec = fx.EffectSpec(
        id="effects-1-impact", kind="impact", source_start=1.86, source_end=2.14,
        timeline_start=1.86, timeline_end=2.14, duration=0.28, intensity=0.4,
        easing="ease_in_out", event_id="hit", confidence=0.95,
        sources=("verified",), parameters={"scale": 1.025}, enabled=True,
    )
    decision = fx.EffectsDecision(
        id="effects-1", profile="impact", enabled=True, rejected=False,
        source_duration=plan.source.duration, timeline_duration=plan.source.duration,
        fps=plan.render.fps, width=plan.render.width, height=plan.render.height,
        window=1.2, window_start=1.4, window_end=2.6, effects=(spec,),
        reasons=("phase8 test",), analysis={"candidate_count": 1},
        evidence={"notes": []},
    )
    assert fx.validate_effect_decision(decision) == ()
    return fx.apply_to_plan(plan, decision)


def make_summary(duration: float, rms_values: list[float],
                 status: str = EvidenceStatus.OK.value) -> avi.AudioSummary:
    window = audio_evidence.WINDOW_SECONDS
    windows = tuple(
        {
            "start": round(index * window, 6),
            "end": round(min((index + 1) * window, duration), 6),
            "rms": float(value), "peak": float(value) * 1.2,
            "bands": {"low": float(value), "mid": float(value), "high": float(value)},
        }
        for index, value in enumerate(rms_values)
        if index * window < duration
    )
    mean = sum(float(item["rms"]) for item in windows) / len(windows) if windows else None
    return avi.AudioSummary(
        source=str(TONE.resolve()), source_sha256="0" * 64, duration=float(duration),
        status=status, sample_rate=audio_evidence.SAMPLE_RATE, window_seconds=window,
        windows=windows, events=(),
        mean_rms=round(mean, 6) if mean is not None else None,
        peak_rms=round(max(float(item["rms"]) for item in windows), 6) if windows else None,
        peak_amplitude=round(max(float(item["peak"]) for item in windows), 6) if windows else None,
        band_energy={"low": mean, "mid": mean, "high": mean} if mean is not None else {},
        silence_seconds=0.0, low_activity_seconds=0.0,
        pcm_bytes_read=sum(len(str(item)) for item in windows),
        elapsed_seconds=0.01, record_ids=("phase8-summary",), notes=(),
    )


def make_op(index: int, operation: str, start: float = 0.0,
            end: float = 4.0, enabled: bool = True) -> avi.VisualOperation:
    return avi.VisualOperation(
        id=f"visual-{index:03d}-{operation}", operation=operation,
        start=start, end=end, enabled=enabled, confidence=0.8,
        phase="phase6", reasons=("phase8 test",),
    )


def make_span(index: int, kind: str, start: float, end: float,
              text: str = "") -> avi.ProtectedSpan:
    return avi.ProtectedSpan(id=f"span-{index:03d}", kind=kind, start=start,
                             end=end, source="explicit", text=text)


def make_context(duration: float, operations: tuple[avi.VisualOperation, ...] = (),
                 spans: tuple[avi.ProtectedSpan, ...] = (),
                 fps: float = 15.0, width: int = 240, height: int = 426) -> avi.VisualContext:
    return avi.VisualContext(
        source_duration=float(duration), timeline_duration=float(duration),
        fps=float(fps), width=width, height=height,
        operations=operations, protected_spans=spans, notes=(),
    )


def with_audio(plan: engine.EditPlan, profile: str = "conservative",
               operations: tuple[avi.VisualOperation, ...] = (),
               spans: tuple[avi.ProtectedSpan, ...] = (),
               status: str = EvidenceStatus.OK.value) -> engine.EditPlan:
    duration = plan.source.duration
    count = max(1, math.ceil(duration / audio_evidence.WINDOW_SECONDS))
    values = [0.0] * count if status == EvidenceStatus.NO_AUDIO.value else [0.05] * count
    summary = make_summary(duration, values, status)
    context = make_context(duration, operations, spans, plan.render.fps,
                           plan.render.width, plan.render.height)
    checks = avi.validate_sync(plan, summary, context, ())
    decision = avi.decide_integration(summary, context, profile, checks)
    assert avi.validate_integration_decision(decision) == ()
    return avi.apply_to_plan(plan, decision)


def assert_output(test: unittest.TestCase, result: dict, source: Path,
                  proof_window: bool = False) -> None:
    output = Path(result.get("output_path") or result["output"])
    source_info = media_probe.probe_media(source)
    output_info = media_probe.probe_media(output)
    expected_duration = float(result.get("expected_duration", source_info.duration)) if proof_window else source_info.duration
    tolerance = max(0.2, expected_duration * 0.05)
    test.assertTrue(output.is_file())
    test.assertGreater(output.stat().st_size, 0)
    test.assertEqual((output_info.video_width, output_info.video_height),
                     (source_info.video_width, source_info.video_height))
    test.assertEqual(output_info.has_audio, source_info.has_audio)
    test.assertLessEqual(abs(output_info.duration - expected_duration), tolerance)
    decode_flag = result.get("full_decode_ok", result.get("full_decode_validated"))
    if decode_flag is not None:
        test.assertTrue(decode_flag)
    test.assertEqual(result.get("quality_flags", []), [])
    test.assertEqual(result.get("probe_checks", []), [])


@unittest.skipUnless(FFMPEG, "ffmpeg is required for Phase 8 media tests")
class Phase8PlannerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        make_media(TONE)
        make_media(HORIZONTAL, duration=3.0, width=320, height=180, audio=False)

    def test_module_has_no_application_side_effects(self) -> None:
        source = (ROOT / "postclip_final_integration.py").read_text(encoding="utf-8")
        for forbidden in ("FastAPI", "attach(app", "@app.get", "@app.post", "JobQueue", "reedit."):
            self.assertNotIn(forbidden, source)

    def test_default_no_decisions_is_noop(self) -> None:
        plan = make_plan(TONE, "p8_plan_noop")
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.NOOP)
        self.assertEqual(executed.combined_operations, ())
        self.assertEqual(executed.encoding_passes, 1)
        self.assertEqual(executed.intermediate_files, 0)
        self.assertEqual(executed.stages[0].action, "unified")

    def test_execution_plan_roundtrip(self) -> None:
        plan = with_grade(make_plan(TONE, "p8_roundtrip"), TONE)
        executed = phase8.build_execution_plan(plan)
        restored = phase8.ExecutionPlan.from_mapping(executed.to_dict())
        self.assertEqual(restored, executed)
        self.assertEqual(phase8.validate_execution_plan(restored), ())

    def test_invalid_execution_plan_is_rejected(self) -> None:
        plan = make_plan(TONE, "p8_invalid_plan")
        executed = phase8.build_execution_plan(plan)
        bad = replace(executed, encoding_passes=2)
        self.assertTrue(phase8.validate_execution_plan(bad))

    def test_grade_only_uses_grade_renderer(self) -> None:
        plan = with_grade(make_plan(TONE, "p8_grade_only"), TONE)
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.FULL_UNIFIED)
        self.assertEqual(executed.combined_operations, ("grading",))
        self.assertIn("render_grade", executed.stages[0].renderer)

    def test_motion_only_uses_motion_renderer(self) -> None:
        plan = with_motion(make_plan(TONE, "p8_motion_only"))
        executed = phase8.build_execution_plan(plan)
        self.assertIn("render_motion", executed.stages[0].renderer)

    def test_grade_motion_finishing_are_unified_once(self) -> None:
        plan = with_finishing(with_motion(with_grade(make_plan(TONE, "p8_unified"), TONE)), TONE)
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.FULL_UNIFIED)
        self.assertEqual(set(executed.combined_operations), {"grading", "motion", "finishing"})
        self.assertEqual(len(executed.stages), 1)
        self.assertEqual(len(executed.combined_operations), len(set(executed.combined_operations)))
        self.assertEqual(executed.encoding_passes, 1)

    def test_transition_uses_separate_proof_stage(self) -> None:
        plan = with_transition(make_plan(TONE, "p8_transition", split=True))
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.TRANSITION_STAGE)
        self.assertEqual(executed.separate_operations, ("transitions",))
        self.assertIn("render_transition", executed.stages[0].renderer)

    def test_effects_uses_separate_proof_stage(self) -> None:
        plan = with_effects(make_plan(TONE, "p8_effects"))
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.EFFECTS_STAGE)
        self.assertEqual(executed.separate_operations, ("effects",))
        self.assertIn("render_effects", executed.stages[0].renderer)

    def test_transition_plus_effects_is_rejected(self) -> None:
        plan = with_effects(with_transition(make_plan(TONE, "p8_t_plus_fx", split=True)))
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.REJECTED)
        self.assertEqual(executed.encoding_passes, 0)
        self.assertTrue(any("different proof windows" in reason for reason in executed.reasons))

    def test_transition_plus_finishing_is_rejected(self) -> None:
        plan = with_finishing(with_transition(make_plan(TONE, "p8_t_plus_fin", split=True)), TONE)
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.REJECTED)

    def test_effects_plus_audio_is_rejected(self) -> None:
        plan = with_audio(with_effects(make_plan(TONE, "p8_fx_plus_audio")),
                          operations=(make_op(1, "effects"),))
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.REJECTED)

    def test_speed_ramp_is_rejected_before_render(self) -> None:
        plan = make_plan(TONE, "p8_speed")
        ramp = engine.SpeedRamp("ramp-1", 1.0, 1.6, factor=2.0, enabled=True)
        plan = replace(plan, decisions=replace(plan.decisions, speed=(ramp,)))
        self.assertTrue(engine.validate_plan(plan))
        with self.assertRaises((engine.PlanError, phase8.IntegrationError)):
            phase8.build_execution_plan(plan)

    def test_audio_allow_uses_phase7_renderer(self) -> None:
        plan = with_audio(with_grade(make_plan(TONE, "p8_audio_allow"), TONE),
                          operations=(make_op(1, "grading"),))
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.FULL_UNIFIED)
        self.assertIn("render_integration", executed.stages[0].renderer)
        self.assertEqual(executed.audit["audio"]["enabled"], True)

    def test_audio_gate_disables_motion_without_rejecting(self) -> None:
        spans = (make_span(1, "word", 0.5, 1.0, text="word"),)
        operations = (make_op(1, "motion"),)
        plan = with_audio(with_motion(make_plan(TONE, "p8_gate_protect")),
                          profile="speech_safe", operations=operations, spans=spans)
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.FULL_UNIFIED)
        self.assertNotIn("motion", executed.combined_operations)
        self.assertIn("motion", executed.skipped_operations)

    def test_no_audio_status_retains_grade(self) -> None:
        plan = with_audio(with_grade(make_plan(TONE, "p8_no_audio"), TONE),
                          operations=(make_op(1, "grading"),),
                          status=EvidenceStatus.NO_AUDIO.value)
        executed = phase8.build_execution_plan(plan)
        self.assertEqual(executed.mode, phase8.FULL_UNIFIED)
        self.assertIn("render_integration", executed.stages[0].renderer)
        self.assertIn("grading", executed.combined_operations)

    def test_prepare_render_is_b_only(self) -> None:
        plan = make_plan(TONE, "p8_b_only")
        with self.assertRaises((storage.StorageError, engine.OutputSafetyError)):
            phase8.prepare_render(plan, data_root=Path(r"C:\Temp\phase8"))

    def test_source_outside_project_is_rejected(self) -> None:
        with self.assertRaises((storage.StorageError, engine.SourceError)):
            engine.describe_source(Path(r"C:\Windows\win.ini"))

    def test_plan_saveload_backward_compatibility(self) -> None:
        plan = with_finishing(with_grade(make_plan(TONE, "p8_compat"), TONE), TONE)
        path = engine.save_plan(plan, data_root=TEMP_DIR / "plans")
        restored = engine.load_plan(path, data_root=TEMP_DIR / "plans")
        self.assertEqual(restored.plan_version, engine.PLAN_VERSION)
        self.assertEqual(phase8.build_execution_plan(restored).mode, phase8.FULL_UNIFIED)

    def test_cancel_before_render_runs_no_ffmpeg(self) -> None:
        plan = make_plan(TONE, "p8_cancel")
        with mock.patch.object(phase8, "render_noop", side_effect=AssertionError("must not render")):
            with self.assertRaises(phase8.ExecutionError):
                phase8.execute(plan, cancel=lambda: True)
        self.assertFalse((engine.output_root(TEMP_DIR / "cancel") / "p8_cancel.mp4").exists())


@unittest.skipUnless(FFMPEG, "ffmpeg is required for Phase 8 media tests")
class Phase8RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not TONE.is_file():
            make_media(TONE)
        if not HORIZONTAL.is_file():
            make_media(HORIZONTAL, duration=3.0, width=320, height=180, audio=False)
        cls.data_root = TEMP_DIR / "render"

    def _execute(self, plan: engine.EditPlan, suffix: str) -> dict:
        return phase8.execute(
            plan, output_name=f"{plan.id}_{suffix}_{uuid.uuid4().hex[:6]}",
            data_root=self.data_root, timeout=180.0,
        )

    def test_noop_render_preserves_source_and_output(self) -> None:
        plan = make_plan(TONE, "p8_render_noop")
        before = sha256(TONE)
        result = self._execute(plan, "noop")
        assert_output(self, result, TONE)
        self.assertEqual(sha256(TONE), before)
        self.assertEqual(result["phase8"]["execution_plan"]["mode"], phase8.NOOP)
        self.assertEqual(result["phase8"]["encoding_passes"], 1)
        self.assertEqual(result["phase8"]["intermediate_files"], 0)

    def test_noop_render_preserves_missing_audio(self) -> None:
        plan = make_plan(HORIZONTAL, "p8_render_horizontal")
        result = self._execute(plan, "horizontal")
        assert_output(self, result, HORIZONTAL)
        self.assertFalse(media_probe.probe_media(Path(result["output_path"])).has_audio)

    def test_noop_output_collision_and_explicit_overwrite(self) -> None:
        plan = make_plan(TONE, "p8_collision")
        name = f"p8_collision_{uuid.uuid4().hex[:6]}"
        first = phase8.execute(plan, output_name=name, data_root=self.data_root, timeout=180.0)
        self.assertTrue(Path(first["output_path"]).is_file())
        with self.assertRaises(engine.OutputSafetyError):
            phase8.execute(plan, output_name=name, data_root=self.data_root, timeout=180.0)
        second = phase8.execute(plan, output_name=name, data_root=self.data_root,
                                allow_overwrite=True, timeout=180.0)
        self.assertEqual(second["output_path"], first["output_path"])

    def test_noop_failure_removes_partial_artifact(self) -> None:
        plan = make_plan(TONE, "p8_failure")
        target = engine.output_root(self.data_root) / f"{plan.id}_failure.mp4"

        def fail(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if command and command[0] == "ffmpeg":
                Path(command[-1]).write_bytes(b"partial")
                return subprocess.CompletedProcess(command, 1, "", "forced encoder failure")
            return REAL_RUN(command, **kwargs)

        with mock.patch.object(phase8.encoders, "h264", return_value=[["-c:v", "libx264"]]):
            with mock.patch.object(phase8.subprocess, "run", side_effect=fail):
                with self.assertRaises(phase8.ExecutionError):
                    phase8.render_noop(plan, output_name=f"{plan.id}_failure", data_root=self.data_root)
        self.assertFalse(target.exists())
        self.assertEqual(list(target.parent.glob(f".{target.stem}.*.partial.mp4")), [])

    def test_grade_render(self) -> None:
        plan = with_grade(make_plan(TONE, "p8_render_grade"), TONE)
        result = self._execute(plan, "grade")
        assert_output(self, result, TONE)
        self.assertEqual(result["phase8"]["execution_plan"]["mode"], phase8.FULL_UNIFIED)

    def test_motion_render(self) -> None:
        plan = with_motion(make_plan(TONE, "p8_render_motion"))
        result = self._execute(plan, "motion")
        assert_output(self, result, TONE)

    def test_combined_grade_motion_finishing_render(self) -> None:
        plan = with_finishing(with_motion(with_grade(make_plan(TONE, "p8_render_combined"), TONE)), TONE)
        before = sha256(TONE)
        result = self._execute(plan, "combined")
        assert_output(self, result, TONE)
        self.assertTrue(result.get("grading_applied"))
        self.assertTrue(result.get("motion_applied"))
        self.assertTrue(result.get("finishing_applied"))
        self.assertEqual(sha256(TONE), before)

    def test_transition_render(self) -> None:
        plan = with_transition(make_plan(TONE, "p8_render_transition", split=True))
        result = self._execute(plan, "transition")
        assert_output(self, result, TONE, proof_window=True)
        self.assertEqual(result["phase8"]["execution_plan"]["mode"], phase8.TRANSITION_STAGE)

    def test_effects_render(self) -> None:
        plan = with_effects(make_plan(TONE, "p8_render_effects"))
        result = self._execute(plan, "effects")
        assert_output(self, result, TONE, proof_window=True)
        self.assertEqual(result["phase8"]["execution_plan"]["mode"], phase8.EFFECTS_STAGE)

    def test_audio_aware_render(self) -> None:
        plan = with_audio(with_grade(make_plan(TONE, "p8_render_audio"), TONE),
                          operations=(make_op(1, "grading"),))
        result = self._execute(plan, "audio")
        assert_output(self, result, TONE)
        self.assertIn("render_integration", result["phase8"]["renderer"])

    def test_audio_speech_protection_render(self) -> None:
        spans = (
            make_span(1, "subtitle", 0.4, 1.2, text="नमस्ते दुनिया"),
            make_span(2, "facecam", 0.0, 4.0),
            make_span(3, "gameplay", 0.0, 4.0),
        )
        operations = (make_op(1, "motion"), make_op(2, "subtitles"),
                      make_op(3, "facecam"), make_op(4, "gameplay"))
        plan = with_audio(with_motion(make_plan(TONE, "p8_render_speech")),
                          profile="speech_safe", operations=operations, spans=spans)
        decision = avi.decision_from_plan(plan)
        self.assertTrue(any(item.action == "protect" for item in decision.directives))
        self.assertTrue(any(item.action == "retain" for item in decision.directives
                            if item.operation in {"subtitles", "facecam", "gameplay"}))
        result = self._execute(plan, "speech")
        assert_output(self, result, TONE)

    def test_rejected_combination_executes_no_ffmpeg(self) -> None:
        plan = with_effects(with_transition(make_plan(TONE, "p8_render_reject", split=True)))

        def no_ffmpeg(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            if command and command[0] == "ffmpeg":
                raise AssertionError("must not render")
            return REAL_RUN(command, **kwargs)

        with mock.patch.object(phase8.subprocess, "run", side_effect=no_ffmpeg):
            with self.assertRaises(phase8.ExecutionError):
                self._execute(plan, "reject")

    def test_all_generated_files_are_on_b_drive(self) -> None:
        for path in self.data_root.rglob("*"):
            if path.is_file():
                self.assertTrue(str(path.resolve()).lower().startswith("b:\\"), path)


def tearDownModule() -> None:
    shutil.rmtree(TEMP_DIR, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
