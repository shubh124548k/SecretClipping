"""Focused tests for the isolated adaptive cinematic grading engine."""
from __future__ import annotations

import hashlib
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

import cinematic_grade as grade
import media_probe
import postclip_engine as engine
import storage

FFMPEG = shutil.which("ffmpeg")


def _stats(**overrides):
    data = {
        "source": "B:\\fake.mp4", "width": 160, "height": 288, "duration": 1.0, "fps": 15.0,
        "samples": 8, "luma_mean": 120.0, "luma_median": 120.0, "luma_std": 45.0,
        "luma_p05": 25.0, "luma_p95": 215.0, "shadow_fraction": 0.01,
        "highlight_fraction": 0.01, "saturation_mean": 90.0, "saturation_median": 90.0,
        "saturation_p95": 150.0, "balance_r": 90.0, "balance_g": 90.0, "balance_b": 90.0,
        "frame_luma_variability": 4.0, "frame_saturation_variability": 4.0,
    }
    data.update(overrides)
    return grade.FrameStats.from_mapping(data)


def _decision(**overrides):
    decision = grade.GradingDecision(
        profile="auto", enabled=True, exposure=0.05, contrast=1.04, saturation=1.02,
        temperature=0.01, highlights=-0.02, shadows=0.03, vibrancy=1.01, tint=0.0,
        balance_r=1.0, balance_g=1.0, balance_b=1.0, tonal="filmsoft", rejected=False,
        reasons=("test",), analysis={"samples": 8},
    )
    return replace(decision, **overrides)


@unittest.skipUnless(FFMPEG, "ffmpeg is required for Phase 2 media tests")
class CinematicGradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=storage.TMP_ROOT)
        cls.tmp = Path(cls._tmp.name)
        cls.clips = {
            "dark": cls.tmp / "dark.mp4",
            "bright": cls.tmp / "bright.mp4",
            "normal": cls.tmp / "normal.mp4",
            "saturated": cls.tmp / "saturated.mp4",
        }
        cls._make_clip(cls.clips["dark"], "0x101018", audio=False)
        cls._make_clip(cls.clips["bright"], "0xE8E8E0", audio=False)
        cls._make_clip(cls.clips["normal"], "testsrc2", audio=True)
        cls._make_clip(cls.clips["saturated"], "0xFF00FF", audio=False)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @staticmethod
    def _make_clip(path: Path, source: str, audio: bool) -> None:
        command = [
            "ffmpeg", "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c={source}:s=160x288:d=1:r=15" if source != "testsrc2"
            else "testsrc2=s=160x288:d=1:r=15",
        ]
        if audio:
            command += ["-f", "lavfi", "-i", "sine=frequency=440:duration=1"]
        command += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
        if audio:
            command += ["-c:a", "aac", "-shortest"]
        command.append(str(path))
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        if result.returncode != 0:
            raise RuntimeError(f"test clip creation failed: {result.stderr[-800:]}")

    def test_frame_analysis_missing_source(self):
        with self.assertRaises(grade.AnalysisError):
            grade.analyze_clip(self.tmp / "missing.mp4")

    def test_frame_analysis_dark_bright_and_saturated(self):
        dark = grade.analyze_clip(self.clips["dark"], samples=4)
        bright = grade.analyze_clip(self.clips["bright"], samples=4)
        saturated = grade.analyze_clip(self.clips["saturated"], samples=4)
        self.assertLess(dark.luma_median, bright.luma_median)
        self.assertGreaterEqual(dark.samples, 3)
        self.assertGreater(saturated.saturation_mean, dark.saturation_mean)
        self.assertLessEqual(dark.highlight_fraction, 1.0)

    def test_adaptive_dark_bright_and_saturation_decisions(self):
        dark = grade.decide_grading(_stats(luma_median=35, luma_std=22, saturation_mean=70))
        bright = grade.decide_grading(_stats(luma_median=190, luma_std=60, highlight_fraction=0.03))
        saturated = grade.decide_grading(_stats(saturation_mean=175))
        self.assertTrue(dark.enabled)
        self.assertGreater(dark.exposure, 0)
        self.assertGreater(dark.contrast, 1.0)
        self.assertTrue(bright.enabled)
        self.assertLess(bright.exposure, 0)
        self.assertLess(bright.highlights, 0)
        self.assertTrue(saturated.enabled)
        self.assertLessEqual(saturated.saturation, 1.0)
        self.assertLess(saturated.vibrancy, 1.02)

    def test_color_balance_decision_is_directional(self):
        cool = grade.decide_grading(_stats(balance_r=115, balance_b=70))
        warm = grade.decide_grading(_stats(balance_r=70, balance_b=115))
        self.assertLess(cool.temperature, 0)
        self.assertGreater(warm.temperature, 0)
        self.assertLess(cool.balance_r, 1.0)
        self.assertGreater(cool.balance_b, 1.0)

    def test_unstable_and_clipped_footage_is_rejected(self):
        unstable = grade.decide_grading(_stats(frame_luma_variability=50))
        clipped = grade.decide_grading(_stats(shadow_fraction=0.25, highlight_fraction=0.25))
        for decision in (unstable, clipped):
            self.assertTrue(decision.rejected)
            self.assertFalse(decision.enabled)
            self.assertTrue(decision.reasons)
        self.assertEqual(grade.grading_filter(unstable), "")

    def test_invalid_decision_parameters_are_rejected(self):
        self.assertTrue(grade.validate_grading_decision(_decision()) == ())
        self.assertTrue(grade.validate_grading_decision(_decision(exposure=1.0)))
        self.assertTrue(grade.validate_grading_decision(_decision(profile="unknown")))
        self.assertTrue(grade.validate_grading_decision(_decision(rejected=True)))
        with self.assertRaises(grade.DecisionError):
            grade.GradingDecision.from_mapping({**_decision().to_dict(), "exposure": 9.0})

    def test_decision_roundtrip_is_json_safe(self):
        decision = grade.decide_grading(_stats(), profile="cool")
        restored = grade.GradingDecision.from_mapping(decision.to_dict())
        self.assertEqual(restored, decision)
        self.assertEqual(restored.to_dict(), decision.to_dict())

    def test_plan_integration_preserves_plan_version(self):
        source = engine.describe_source(self.clips["normal"])
        plan = engine.new_plan(source, name="grading-plan")
        decision = grade.decide_grading(grade.analyze_clip(self.clips["normal"], samples=4))
        graded = grade.apply_to_plan(plan, decision)
        self.assertEqual(graded.plan_version, 1)
        self.assertEqual(graded.engine_version, engine.ENGINE_VERSION)
        self.assertEqual(engine.validate_plan(graded), ())
        self.assertEqual(grade.decision_from_plan(graded), decision)
        restored = engine.EditPlan.from_json(graded.to_json())
        self.assertEqual(grade.decision_from_plan(restored), decision)
        self.assertEqual(restored.to_dict(), graded.to_dict())

    def test_tampered_plan_metadata_is_rejected(self):
        source = engine.describe_source(self.clips["normal"])
        plan = engine.new_plan(source, name="tampered")
        graded = grade.apply_to_plan(plan, grade.decide_grading(_stats()))
        metadata = dict(graded.metadata)
        metadata[grade.GRADING_KEY] = {**graded.metadata[grade.GRADING_KEY], "exposure": 0.5}
        with self.assertRaises(grade.DecisionError):
            grade.decision_from_plan(replace(graded, metadata=metadata))

    def test_output_path_safety_and_source_overwrite_prevention(self):
        source = engine.describe_source(self.clips["normal"])
        plan = engine.new_plan(source, name="unsafe")
        graded = grade.apply_to_plan(plan, grade.decide_grading(_stats()))
        data = self.tmp / "data"
        with self.assertRaises(engine.OutputSafetyError):
            grade.render_grade(graded, output_name="../escape", data_root=data)
        root = engine.output_root(data)
        root.mkdir(parents=True, exist_ok=True)
        inside_source = root / "source.mp4"
        shutil.copy2(self.clips["normal"], inside_source)
        inside_plan = engine.new_plan(engine.describe_source(inside_source), name="inside")
        inside_plan = grade.apply_to_plan(inside_plan, grade.decide_grading(_stats()))
        with self.assertRaises(engine.OutputSafetyError):
            grade.render_grade(inside_plan, output_name="graded", data_root=data)

    def test_missing_input_fails_before_render(self):
        source = engine.describe_source(self.clips["normal"])
        plan = engine.new_plan(source, name="missing-input")
        graded = grade.apply_to_plan(plan, grade.decide_grading(_stats()))
        broken = replace(graded, source=replace(source, path=str(self.tmp / "gone.mp4")))
        with self.assertRaises(engine.PlanError):
            grade.render_grade(broken, data_root=self.tmp / "data")

    def test_render_failure_does_not_publish_output(self):
        source = engine.describe_source(self.clips["normal"])
        plan = engine.new_plan(source, name="render-failure")
        graded = grade.apply_to_plan(plan, grade.decide_grading(_stats()))
        data = self.tmp / "failure-data"
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if isinstance(command, list) and command and command[0] == "ffmpeg" and "-vf" in command:
                return subprocess.CompletedProcess(command, 1, "", "forced grading failure")
            return real_run(command, *args, **kwargs)

        with mock.patch.object(grade.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(grade.RenderError):
                grade.render_grade(graded, data_root=data)
        self.assertFalse((engine.output_root(data) / "render-failure.mp4").exists())
        self.assertEqual(list(engine.output_root(data).glob("*.partial.mp4")), [])

    def test_stable_filter_chain_does_not_use_optional_filters(self):
        decision = grade.decide_grading(_stats())
        chain = grade.grading_filter(decision)
        self.assertIn("eq=", chain)
        self.assertIn("curves=", chain)
        self.assertIn("colorbalance=", chain)
        self.assertNotIn("vibrance=", chain)

    def test_real_render_preserves_audio_duration_and_resolution(self):
        before_hash = hashlib.sha256(self.clips["normal"].read_bytes()).hexdigest()
        source = engine.describe_source(self.clips["normal"])
        plan = engine.new_plan(source, name="real-grade")
        decision = grade.decide_grading(grade.analyze_clip(self.clips["normal"], samples=5))
        graded = grade.apply_to_plan(plan, decision)
        data = self.tmp / "render-data"
        with mock.patch.dict(os.environ, {"NEONCLIPPING_ENCODER": "x264"}):
            result = grade.render_grade(graded, data_root=data)
        output = Path(result["output"])
        self.assertTrue(output.is_file())
        self.assertEqual(output.parent.name, "postclip")
        self.assertEqual(hashlib.sha256(self.clips["normal"].read_bytes()).hexdigest(), before_hash)
        info = media_probe.probe_media(output)
        self.assertEqual([info.video_width, info.video_height], [160, 288])
        self.assertTrue(info.has_audio)
        self.assertLess(abs(info.duration - source.duration), 0.2)
        self.assertEqual(result["input_has_audio"], result["output_has_audio"])
        self.assertEqual(result["output_resolution"], result["input_resolution"])
        self.assertFalse(result["quality_flags"])
        self.assertGreater(result["elapsed_seconds"], 0)

    def test_phase1_engine_has_no_render_entry_point(self):
        self.assertFalse(hasattr(engine, "render_grade"))
        self.assertFalse(hasattr(engine, "grading_filter"))


if __name__ == "__main__":
    unittest.main()
