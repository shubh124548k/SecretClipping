"""Focused tests for the isolated Phase 3 smooth dynamic motion engine."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cinematic_grade
import dynamic_motion as motion
import media_probe
import postclip_engine as engine
import storage

FFMPEG = shutil.which("ffmpeg")


def _stats(**overrides):
    data = {
        "source": "B:\\fake.mp4", "width": 160, "height": 288, "duration": 2.0,
        "fps": 15.0, "samples": 8, "luma_mean": 90.0, "luma_std": 35.0,
        "edge_mean": 0.035, "edge_p95": 0.08, "diff_mean": 1.0, "diff_p95": 8.0,
        "scene_changes": 0, "drift_x": 0.0, "drift_y": 0.0, "stability": 0.95,
        "activity_center": 0.04, "activity_left": 0.03, "activity_right": 0.03,
        "activity_top": 0.03, "activity_bottom": 0.03,
        "safe_margin_x": 0.008, "safe_margin_y": 0.008,
        "direction_x": 0.0, "direction_y": 0.0,
    }
    data.update(overrides)
    return motion.MotionStats.from_mapping(data)


def _decision(**overrides):
    base = motion.MotionDecision(
        profile="auto", kind="zoom_in", easing="ease_in_out", enabled=True, rejected=False,
        duration=2.0, fps=15.0, width=160, height=288, start=0.0, end=2.0,
        scale_start=1.0, scale_end=1.03, x_start=0.5, x_end=0.5, y_start=0.5, y_end=0.5,
        intensity=0.4, safe_margin_x=0.003, safe_margin_y=0.003,
        reasons=("test",), analysis={"samples": 8},
    )
    return replace(base, **overrides)


def _pan(**overrides):
    base = _decision(
        kind="pan_left", scale_start=1.04, scale_end=1.04,
        x_start=0.506, x_end=0.494, safe_margin_x=0.003, safe_margin_y=0.003,
    )
    return replace(base, **overrides)


def _grade_decision():
    return cinematic_grade.GradingDecision(
        profile="auto", enabled=True, exposure=0.02, contrast=1.02, saturation=1.01,
        temperature=0.0, highlights=0.0, shadows=0.01, vibrancy=1.0, tint=0.0,
        balance_r=1.0, balance_g=1.0, balance_b=1.0, tonal="filmsoft",
        rejected=False, reasons=("test",), analysis={"samples": 8},
    )


@unittest.skipUnless(FFMPEG, "ffmpeg is required for Phase 3 media tests")
class DynamicMotionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=storage.TMP_ROOT)
        cls.tmp = Path(cls._tmp.name)
        cls.static = cls.tmp / "static.mp4"
        cls.moving = cls.tmp / "moving.mp4"
        cls.audio = cls.tmp / "audio.mp4"
        cls._make_clip(cls.static, "color=c=0x2a3a55:s=160x288:d=2:r=15")
        cls._make_clip(cls.moving, "testsrc2=s=160x288:d=2:r=15")
        cls._make_clip(cls.audio, "color=c=0x3a4a65:s=160x288:d=2:r=15", audio=True)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @staticmethod
    def _make_clip(path: Path, lavfi: str, audio: bool = False):
        command = ["ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", lavfi]
        if audio:
            command += ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
        command += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
        if audio:
            command += ["-c:a", "aac", "-shortest"]
        command.append(str(path))
        result = subprocess.run(command, capture_output=True, text=True, timeout=90)
        if result.returncode != 0:
            raise RuntimeError(f"test clip creation failed: {result.stderr[-800:]}")

    def test_frame_analysis_missing_source(self):
        with self.assertRaises(motion.AnalysisError):
            motion.analyze_clip(self.tmp / "missing.mp4")

    def test_frame_analysis_distinguishes_static_and_moving(self):
        static = motion.analyze_clip(self.static, samples=6)
        moving = motion.analyze_clip(self.moving, samples=6)
        self.assertGreater(moving.diff_mean, static.diff_mean)
        self.assertGreater(moving.edge_mean, static.edge_mean)
        self.assertEqual([static.width, static.height], [160, 288])
        self.assertGreaterEqual(static.samples, 3)

    def test_adaptive_static_footage_gets_gentle_motion(self):
        decision = motion.decide_motion(_stats(), "auto")
        self.assertTrue(decision.enabled)
        self.assertFalse(decision.rejected)
        self.assertEqual(decision.kind, "zoom_in")
        self.assertLess(decision.scale_end, 1.06)
        self.assertTrue(decision.reasons)

    def test_adaptive_busy_or_short_footage_rejects_motion(self):
        busy = motion.decide_motion(_stats(diff_mean=45.0, stability=0.30), "auto")
        short = motion.decide_motion(_stats(duration=1.0), "auto")
        clipped = motion.decide_motion(_stats(scene_changes=3), "auto")
        for decision in (busy, short, clipped):
            self.assertFalse(decision.enabled)
            self.assertTrue(decision.rejected)
            self.assertEqual(motion.validate_motion_decision(decision), ())
            self.assertEqual(motion.motion_filter(decision), "")

        plan = engine.new_plan(engine.describe_source(self.static), name="short-no-motion")
        attached = motion.apply_to_plan(plan, short)
        self.assertEqual(motion.decision_from_plan(attached), short)

    def test_no_motion_allows_odd_source_dimensions(self):
        decision = motion.decide_motion(_stats(width=161, height=289), "off")
        self.assertEqual(motion.validate_motion_decision(decision), ())
        plan = engine.new_plan(engine.describe_source(self.static), name="odd-no-motion")
        self.assertEqual(motion.decision_from_plan(motion.apply_to_plan(plan, decision)), decision)

    def test_profile_off_returns_intentional_no_motion(self):
        decision = motion.decide_motion(_stats(), "off")
        self.assertFalse(decision.enabled)
        self.assertFalse(decision.rejected)
        self.assertEqual(decision.kind, "none")
        self.assertEqual(motion.motion_at(decision, 1.0), (1.0, 0.5, 0.5))

    def test_easing_behavior(self):
        for easing in sorted(motion.EASINGS):
            values = [motion.ease(index / 10.0, easing) for index in range(11)]
            self.assertEqual(values[0], 0.0)
            self.assertEqual(values[-1], 1.0)
            self.assertTrue(all(a <= b for a, b in zip(values, values[1:])))
        self.assertAlmostEqual(motion.ease(0.5, "ease_in"), 0.25)
        self.assertAlmostEqual(motion.ease(0.5, "ease_out"), 0.75)
        self.assertAlmostEqual(motion.ease(0.5, "ease_in_out"), 0.5)

    def test_zoom_interpolation(self):
        decision = _decision(kind="zoom_in", scale_start=1.0, scale_end=1.04)
        start = motion.motion_at(decision, 0.0)
        middle = motion.motion_at(decision, 1.0)
        end = motion.motion_at(decision, 2.0)
        self.assertEqual(start[0], 1.0)
        self.assertEqual(end[0], 1.04)
        self.assertAlmostEqual(middle[0], 1.02)
        self.assertEqual(motion.motion_at(decision, -1.0), start)
        self.assertEqual(motion.motion_at(decision, 5.0), end)

    def test_horizontal_and_vertical_pan_interpolation(self):
        horizontal = _pan(kind="pan_right", x_start=0.494, x_end=0.506, y_start=0.5, y_end=0.5)
        vertical = _pan(kind="pan_up", x_start=0.5, x_end=0.5, y_start=0.506, y_end=0.494, safe_margin_y=0.003)
        self.assertLess(motion.motion_at(horizontal, 0.0)[1], motion.motion_at(horizontal, 2.0)[1])
        self.assertGreater(motion.motion_at(vertical, 0.0)[2], motion.motion_at(vertical, 2.0)[2])
        self.assertEqual(motion.motion_at(horizontal, 1.0)[1], 0.5)
        self.assertEqual(motion.motion_at(vertical, 1.0)[2], 0.5)

    def test_motion_continuity(self):
        for decision in (
            _decision(kind="push_in", scale_end=1.05, x_end=0.505, y_end=0.495),
            _pan(),
            _pan(kind="pan_down", x_start=0.5, x_end=0.5, y_start=0.494, y_end=0.506),
        ):
            self.assertEqual(motion.validate_motion_decision(decision), ())
            metrics = motion.continuity_metrics(decision)
            self.assertLessEqual(metrics["max_scale_step"], 0.02)
            self.assertLessEqual(metrics["max_x_step"], 0.02)
            self.assertLessEqual(metrics["max_y_step"], 0.02)

    def test_invalid_motion_parameters(self):
        cases = (
            _decision(profile="unknown"),
            _decision(kind="fade"),
            _decision(easing="bounce"),
            _decision(scale_end=1.20),
            _decision(scale_start=0.9),
            _decision(intensity=2.0),
            _decision(rejected=True),
            _decision(kind="none", enabled=True),
        )
        for decision in cases:
            self.assertTrue(motion.validate_motion_decision(decision))
        with self.assertRaises(motion.DecisionError):
            motion.MotionDecision.from_mapping({**_decision().to_dict(), "scale_end": 1.5})

    def test_invalid_time_ranges(self):
        cases = (
            _decision(start=-1.0),
            _decision(end=0.0),
            _decision(end=3.0),
            _decision(start=1.0, end=1.4),
        )
        for decision in cases:
            self.assertTrue(motion.validate_motion_decision(decision))

    def test_crop_boundary_safety(self):
        safe = _pan(x_start=0.506, x_end=0.494, safe_margin_x=0.003)
        unsafe = _pan(x_start=0.53, x_end=0.47, safe_margin_x=0.003)
        self.assertEqual(motion.validate_motion_decision(safe), ())
        self.assertTrue(motion.validate_motion_decision(unsafe))
        self.assertLessEqual(motion.continuity_metrics(safe)["max_x_step"], 0.002)

    def test_decision_roundtrip_is_json_safe(self):
        decision = motion.decide_motion(_stats(), "zoom")
        restored = motion.MotionDecision.from_mapping(decision.to_dict())
        self.assertEqual(restored, decision)
        self.assertEqual(restored.to_dict(), decision.to_dict())
        self.assertIsInstance(json.loads(json.dumps(decision.to_dict())), dict)

    def test_plan_integration_and_tamper_detection(self):
        source = engine.describe_source(self.static)
        plan = engine.new_plan(source, name="motion-plan")
        before = plan.decisions
        decision = motion.decide_motion(motion.analyze_clip(self.static, samples=5), "zoom")
        graded = motion.apply_to_plan(plan, decision)
        self.assertEqual(graded.plan_version, 1)
        self.assertEqual(graded.engine_version, engine.ENGINE_VERSION)
        self.assertEqual(engine.validate_plan(graded), ())
        self.assertEqual(motion.decision_from_plan(graded), decision)
        restored = engine.EditPlan.from_json(graded.to_json())
        self.assertEqual(motion.decision_from_plan(restored), decision)
        self.assertEqual(before.color_grade, graded.decisions.color_grade)
        self.assertEqual(before.transitions, graded.decisions.transitions)
        self.assertEqual(before.effects, graded.decisions.effects)
        self.assertEqual(before.speed, graded.decisions.speed)
        metadata = dict(graded.metadata)
        metadata[motion.MOTION_KEY] = {**metadata[motion.MOTION_KEY], "scale_end": 1.5}
        with self.assertRaises(motion.DecisionError):
            motion.decision_from_plan(replace(graded, metadata=metadata))

    def test_phase2_grading_compatibility(self):
        plan = engine.new_plan(engine.describe_source(self.static), name="motion-grade")
        graded = cinematic_grade.apply_to_plan(plan, _grade_decision())
        moved = motion.apply_to_plan(graded, _decision(kind="zoom_in", scale_end=1.03))
        self.assertEqual(cinematic_grade.decision_from_plan(moved), _grade_decision())
        self.assertEqual(moved.decisions.color_grade, graded.decisions.color_grade)
        result = motion.render_motion(moved, data_root=self.tmp / "grade-compat-data")
        self.assertTrue(result["grading_applied"])
        self.assertIn("eq=", result["filter"])
        self.assertIn("zoompan=", result["filter"])

    def test_output_path_safety_and_source_overwrite_prevention(self):
        plan = engine.new_plan(engine.describe_source(self.static), name="unsafe-motion")
        graded = motion.apply_to_plan(plan, _decision())
        data = self.tmp / "unsafe-data"
        with self.assertRaises(engine.OutputSafetyError):
            motion.render_motion(graded, output_name="../escape", data_root=data)
        root = engine.output_root(data)
        root.mkdir(parents=True, exist_ok=True)
        inside = root / "source.mp4"
        shutil.copy2(self.static, inside)
        inside_plan = motion.apply_to_plan(
            engine.new_plan(engine.describe_source(inside), name="inside"), _decision()
        )
        with self.assertRaises(engine.OutputSafetyError):
            motion.render_motion(inside_plan, output_name="graded", data_root=data)

    def test_missing_source_fails_before_render(self):
        source = engine.describe_source(self.static)
        plan = motion.apply_to_plan(engine.new_plan(source, name="missing-motion"), _decision())
        broken = replace(plan, source=replace(source, path=str(self.tmp / "gone.mp4")))
        with self.assertRaises(engine.PlanError):
            motion.render_motion(broken, data_root=self.tmp / "missing-data")

    def test_render_failure_does_not_publish(self):
        plan = motion.apply_to_plan(
            engine.new_plan(engine.describe_source(self.static), name="render-failure"), _decision()
        )
        data = self.tmp / "failure-data"
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if isinstance(command, list) and command and command[0] == "ffmpeg" and "-vf" in command:
                return subprocess.CompletedProcess(command, 1, "", "forced motion render failure")
            return real_run(command, *args, **kwargs)

        with mock.patch.object(motion.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(motion.RenderError):
                motion.render_motion(plan, data_root=data)
        self.assertFalse((engine.output_root(data) / "render-failure.mp4").exists())
        self.assertEqual(list(engine.output_root(data).glob("*.partial.mp4")), [])

    def test_filter_is_smooth_zoompan_without_forbidden_effects(self):
        chain = motion.motion_filter(_decision(kind="push_in", scale_end=1.05, x_end=0.505))
        self.assertIn("zoompan=", chain)
        self.assertIn(":d=1:", chain)
        self.assertIn(":fps=15.00000000", chain)
        for forbidden in ("setpts", "minterpolate", "tblend", "tmix", "fade", "shake", "boxblur"):
            self.assertNotIn(forbidden, chain)

    def test_real_render_preserves_integrity(self):
        before_hash = hashlib.sha256(self.audio.read_bytes()).hexdigest()
        plan = engine.new_plan(engine.describe_source(self.audio), name="real-motion")
        decision = _decision(kind="zoom_in", scale_end=1.03)
        graded = motion.apply_to_plan(plan, decision)
        data = self.tmp / "real-data"
        with mock.patch.dict(os.environ, {"NEONCLIPPING_ENCODER": "x264"}):
            result = motion.render_motion(graded, data_root=data)
        output = Path(result["output"])
        self.assertTrue(output.is_file())
        self.assertEqual(output.parent.name, "postclip")
        self.assertEqual(hashlib.sha256(self.audio.read_bytes()).hexdigest(), before_hash)
        info = media_probe.probe_media(output)
        self.assertEqual([info.video_width, info.video_height], [160, 288])
        self.assertTrue(info.has_audio)
        self.assertLess(abs(info.duration - 2.0), 0.2)
        self.assertEqual(result["input_has_audio"], result["output_has_audio"])
        self.assertEqual(result["input_resolution"], result["output_resolution"])
        self.assertEqual(result["input_aspect"], result["output_aspect"])
        self.assertFalse(result["quality_flags"])
        self.assertGreater(result["elapsed_seconds"], 0)

    def test_real_no_motion_render_is_safe(self):
        plan = engine.new_plan(engine.describe_source(self.static), name="no-motion-render")
        graded = motion.apply_to_plan(plan, motion.decide_motion(_stats(), "off"))
        with mock.patch.dict(os.environ, {"NEONCLIPPING_ENCODER": "x264"}):
            result = motion.render_motion(graded, data_root=self.tmp / "no-motion-data")
        self.assertFalse(result["filter"])
        self.assertTrue(Path(result["output"]).is_file())
        self.assertEqual(result["output_duration"], result["input_duration"])
        self.assertFalse(result["quality_flags"])

    def test_phase1_has_no_motion_render_entry_point(self):
        for name in ("render_motion", "motion_filter", "decide_motion", "analyze_motion"):
            self.assertFalse(hasattr(engine, name))


if __name__ == "__main__":
    unittest.main()
