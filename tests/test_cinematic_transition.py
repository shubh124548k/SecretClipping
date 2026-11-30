"""Focused tests for the isolated Phase 4 cinematic transition engine."""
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

import cinematic_grade as grade
import cinematic_transition as transition
import dynamic_motion as motion
import media_probe
import postclip_engine as engine
import storage

FFMPEG = shutil.which("ffmpeg")


def _stats(**overrides):
    data = {
        "source": "B:\\fake.mp4", "width": 160, "height": 288, "duration": 4.0,
        "fps": 15.0, "boundary": 2.0, "left_start": 1.0, "left_end": 2.0,
        "right_start": 2.0, "right_end": 3.0, "window": 1.0, "samples": 12,
        "luma_before": 100.0, "luma_after": 100.0, "edge_before": 0.05,
        "edge_after": 0.05, "diff_mean": 40.0, "diff_p95": 90.0,
        "temporal_diff": 3.0, "drift_x": 0.0, "drift_y": 0.0,
        "stability": 0.92, "direction_x": 0.0, "direction_y": 0.0,
    }
    data.update(overrides)
    return transition.TransitionStats(**data)


def _decision(**overrides):
    base = transition.TransitionDecision(
        id="transition-1", profile="dissolve", kind="dissolve", direction="right",
        easing="ease_in_out", enabled=True, rejected=False, duration=0.40,
        fps=15.0, width=160, height=288, source_duration=4.0,
        timeline_duration=4.0, boundary=2.0, source_boundary=2.0,
        start=1.80, end=2.20, window=1.0, intensity=0.50, xfade="dissolve",
        reasons=("test",), analysis={"boundary": 2.0},
    )
    return replace(base, **overrides)


def _grade_decision():
    return grade.GradingDecision(
        profile="auto", enabled=True, exposure=0.02, contrast=1.02, saturation=1.01,
        temperature=0.0, highlights=0.0, shadows=0.01, vibrancy=1.0, tint=0.0,
        balance_r=1.0, balance_g=1.0, balance_b=1.0, tonal="filmsoft",
        rejected=False, reasons=("test",), analysis={"samples": 8},
    )


def _motion_decision():
    return motion.MotionDecision(
        profile="zoom", kind="zoom_in", easing="ease_in_out", enabled=True,
        rejected=False, duration=2.0, fps=15.0, width=160, height=288,
        start=0.0, end=2.0, scale_start=1.0, scale_end=1.03,
        x_start=0.5, x_end=0.5, y_start=0.5, y_end=0.5,
        intensity=0.4, safe_margin_x=0.003, safe_margin_y=0.003,
        reasons=("test",), analysis={"samples": 8},
    )


def _segmented_plan(source, name: str):
    plan = engine.new_plan(source, name=name)
    first = replace(
        plan.timeline[0], id="segment-1", start=0.0, end=2.0,
        source_start=0.0, source_end=2.0, label="first",
    )
    second = engine.TimelineSegment(
        "segment-2", 2.0, 4.0, 2.0, 4.0, "second",
    )
    return replace(plan, timeline=(first, second))


@unittest.skipUnless(FFMPEG, "ffmpeg is required for Phase 4 media tests")
class CinematicTransitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(dir=storage.TMP_ROOT)
        cls.tmp = Path(cls._tmp.name)
        cls.hard = cls.tmp / "hard-cut.mp4"
        cls.continuous = cls.tmp / "continuous.mp4"
        cls.hard_audio = cls.tmp / "hard-cut-audio.mp4"
        cls._make_single(cls.continuous, "color=c=0x2a3a55:s=160x288:d=4:r=15")
        cls._make_concat(cls.hard, audio=False)
        cls._make_concat(cls.hard_audio, audio=True)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    @staticmethod
    def _run(command):
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
        if result.returncode != 0:
            raise RuntimeError(f"test media creation failed: {result.stderr[-1000:]}")
        return result

    @classmethod
    def _make_single(cls, path: Path, lavfi: str):
        cls._run([
            "ffmpeg", "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i", lavfi,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ])

    @classmethod
    def _make_concat(cls, path: Path, audio: bool):
        command = [
            "ffmpeg", "-hide_banner", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=red:s=160x288:d=2:r=15",
            "-f", "lavfi", "-i", "color=c=blue:s=160x288:d=2:r=15",
        ]
        if audio:
            command += ["-f", "lavfi", "-i", "sine=frequency=440:duration=4"]
        command += [
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
            "-map", "[v]", "-c:v", "libx264", "-pix_fmt", "yuv420p",
        ]
        if audio:
            command += ["-map", "2:a:0", "-c:a", "aac", "-shortest"]
        command.append(str(path))
        cls._run(command)

    def test_boundary_analysis_missing_source(self):
        with self.assertRaises(transition.AnalysisError):
            transition.analyze_boundary(self.tmp / "missing.mp4", 2.0, 2.0)

    def test_boundary_analysis_distinguishes_hard_cut_and_continuous(self):
        cut = transition.analyze_boundary(self.hard, 2.0, 2.0)
        steady = transition.analyze_boundary(self.continuous, 2.0, 2.0)
        self.assertGreater(cut.diff_mean, steady.diff_mean + 20.0)
        self.assertEqual([cut.width, cut.height], [160, 288])
        self.assertGreaterEqual(cut.samples, 6)
        self.assertEqual(cut.boundary, 2.0)

    def test_audio_does_not_drive_placement(self):
        silent = transition.analyze_boundary(self.hard, 2.0, 2.0)
        with_audio = transition.analyze_boundary(self.hard_audio, 2.0, 2.0)
        self.assertLess(abs(silent.diff_mean - with_audio.diff_mean), 5.0)
        self.assertLess(abs(silent.temporal_diff - with_audio.temporal_diff), 5.0)
        self.assertNotIn("audio", transition.TransitionStats.__dataclass_fields__)

    def test_continuous_single_shot_gets_no_transition(self):
        stats = _stats(diff_mean=0.0, diff_p95=1.0, temporal_diff=0.0, stability=0.99)
        decision = transition.decide_transition(stats)
        self.assertEqual(decision.kind, "none")
        self.assertFalse(decision.enabled)
        self.assertFalse(decision.rejected)
        self.assertEqual(transition.validate_transition_decision(decision), ())
        self.assertEqual(transition.transition_filter(decision), "")
        self.assertIn("continuous", " ".join(decision.reasons))

    def test_hard_cut_gets_a_real_supported_transition(self):
        stats = transition.analyze_boundary(self.hard, 2.0, 2.0)
        decision = transition.decide_transition(stats, "dissolve")
        self.assertTrue(decision.enabled)
        self.assertFalse(decision.rejected)
        self.assertEqual(decision.kind, "dissolve")
        self.assertIn(decision.xfade, {"dissolve", "fade", "fadeblack"})
        self.assertEqual(transition.validate_transition_decision(decision), ())
        self.assertIn("xfade=transition=dissolve", transition.transition_filter(decision))

    def test_unstable_short_and_unjustified_flash_are_rejected(self):
        unstable = transition.decide_transition(_stats(temporal_diff=45.0, stability=0.20))
        short = transition.decide_transition(_stats(window=0.4, samples=6))
        flash = transition.decide_transition(_stats(diff_mean=12.0), "flash")
        for decision in (unstable, short, flash):
            self.assertFalse(decision.enabled)
            self.assertTrue(decision.rejected)
            self.assertEqual(transition.validate_transition_decision(decision), ())
            self.assertEqual(transition.transition_filter(decision), "")

    def test_all_rendered_profiles_are_implemented(self):
        profiles = {
            "dissolve": "dissolve", "crossfade": "fade", "fade": "fadeblack",
            "zoom": "zoomin", "directional": "wiperight", "whip": "smoothright",
            "motion": "smoothright", "blur": "hblur", "flash": "fadewhite",
        }
        stats = _stats(diff_mean=45.0, diff_p95=120.0)
        for profile, expected in profiles.items():
            decision = transition.decide_transition(stats, profile)
            self.assertTrue(decision.enabled, profile)
            self.assertEqual(decision.xfade, expected, profile)
            self.assertEqual(transition.validate_transition_decision(decision), (), profile)
            self.assertIn(f"xfade=transition={expected}", transition.transition_filter(decision))

    def test_phase5_effect_kinds_are_not_allowed(self):
        self.assertFalse({"impact", "flash_effect", "shake", "speed_ramp"} & transition.KINDS)
        issues = transition.validate_transition_decision(_decision(kind="shake"))
        self.assertTrue(issues)
        self.assertIn("phase 5", " ".join(issues))

    def test_invalid_decision_values_are_rejected(self):
        cases = (
            _decision(id="bad id"),
            _decision(profile="unknown"),
            _decision(kind="impact"),
            _decision(direction="diagonal"),
            _decision(easing="bounce"),
            _decision(width=161),
            _decision(duration=1.2),
            _decision(start=1.0),
            _decision(kind="directional", direction="left"),
            _decision(analysis={"boundary": 3.0}),
            _decision(enabled=False),
            _decision(rejected=True),
        )
        for decision in cases:
            self.assertTrue(transition.validate_transition_decision(decision), str(decision.to_dict()))

    def test_decision_roundtrip_is_json_safe(self):
        decision = transition.decide_transition(_stats(), "dissolve")
        restored = transition.TransitionDecision.from_mapping(decision.to_dict())
        self.assertEqual(restored, decision)
        self.assertEqual(restored.to_dict(), decision.to_dict())
        self.assertIsInstance(json.loads(json.dumps(decision.to_dict())), dict)
        with self.assertRaises(transition.DecisionError):
            transition.TransitionDecision.from_mapping({**decision.to_dict(), "transition_version": 99})

    def test_plan_integration_and_tamper_detection(self):
        plan = _segmented_plan(engine.describe_source(self.hard), "transition-plan")
        self.assertEqual(engine.validate_plan(plan), ())
        decision = transition.decide_for_plan(plan, "dissolve", window=1.0)
        updated = transition.apply_to_plan(plan, decision)
        self.assertEqual(updated.plan_version, 1)
        self.assertEqual(updated.engine_version, engine.ENGINE_VERSION)
        self.assertEqual(engine.validate_plan(updated), ())
        self.assertEqual(transition.decision_from_plan(updated), decision)
        self.assertEqual(len(updated.decisions.transitions), 1)
        self.assertEqual(updated.decisions.transitions[0].kind, "dissolve")
        restored = engine.EditPlan.from_json(updated.to_json())
        self.assertEqual(transition.decision_from_plan(restored), decision)
        self.assertEqual(plan.decisions.transitions, ())
        metadata = dict(updated.metadata)
        metadata[transition.TRANSITION_KEY] = {
            **metadata[transition.TRANSITION_KEY], "duration": 0.75,
        }
        with self.assertRaises(transition.DecisionError):
            transition.decision_from_plan(replace(updated, metadata=metadata))

    def test_no_boundary_and_off_profile_never_attach_transitions(self):
        full = engine.new_plan(engine.describe_source(self.continuous), name="no-boundary")
        none = transition.decide_for_plan(full, "auto", window=1.0)
        self.assertEqual(none.kind, "none")
        attached = transition.apply_to_plan(full, none)
        self.assertEqual(engine.validate_plan(attached), ())
        self.assertFalse(attached.decisions.transitions[0].enabled)
        segmented = _segmented_plan(engine.describe_source(self.hard), "off-profile")
        off = transition.decide_for_plan(segmented, "off", window=1.0)
        self.assertEqual(off.kind, "none")
        self.assertFalse(off.rejected)
        self.assertEqual(transition.transition_filter(off), "")

    def test_output_path_safety_and_source_overwrite_prevention(self):
        plan = _segmented_plan(engine.describe_source(self.hard), "unsafe-transition")
        decided = transition.apply_to_plan(plan, _decision())
        data = self.tmp / "unsafe-data"
        with self.assertRaises(engine.OutputSafetyError):
            transition.render_transition(decided, output_name="../escape", data_root=data)
        root = engine.output_root(data)
        root.mkdir(parents=True, exist_ok=True)
        inside = root / "source.mp4"
        shutil.copy2(self.hard, inside)
        inside_plan = _segmented_plan(engine.describe_source(inside), "inside")
        inside_decided = transition.apply_to_plan(inside_plan, _decision())
        with self.assertRaises(engine.OutputSafetyError):
            transition.render_transition(inside_decided, output_name="cut", data_root=data)

    def test_missing_source_fails_before_render(self):
        source = engine.describe_source(self.hard)
        plan = _segmented_plan(source, "missing-transition")
        decided = transition.apply_to_plan(plan, _decision())
        broken = replace(decided, source=replace(source, path=str(self.tmp / "gone.mp4")))
        with self.assertRaises(engine.PlanError):
            transition.render_transition(broken, data_root=self.tmp / "missing-data")

    def test_render_failure_does_not_publish(self):
        plan = _segmented_plan(engine.describe_source(self.hard), "render-failure")
        decided = transition.apply_to_plan(plan, _decision())
        data = self.tmp / "failure-data"
        real_run = subprocess.run

        def fake_run(command, *args, **kwargs):
            if isinstance(command, list) and command and command[0] == "ffmpeg" and "-filter_complex" in command:
                return subprocess.CompletedProcess(command, 1, "", "forced transition render failure")
            return real_run(command, *args, **kwargs)

        with mock.patch.object(transition.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(transition.RenderError):
                transition.render_transition(decided, data_root=data)
        self.assertFalse((engine.output_root(data) / "render-failure.mp4").exists())
        self.assertEqual(list(engine.output_root(data).glob("*.partial.mp4")), [])

    def test_filter_is_bounded_xfade_without_phase5_effects(self):
        chain = transition.transition_filter(_decision(kind="whip", direction="left", xfade="smoothleft"))
        self.assertIn("xfade=transition=smoothleft", chain)
        self.assertIn(f"duration={transition._num(0.40)}", chain)
        self.assertIn("offset=0", chain)
        for forbidden in ("setpts", "minterpolate", "tblend", "tmix", "shake", "boxblur", "speed"):
            self.assertNotIn(forbidden, chain)

    def test_real_render_preserves_integrity(self):
        before_hash = hashlib.sha256(self.hard_audio.read_bytes()).hexdigest()
        plan = _segmented_plan(engine.describe_source(self.hard_audio), "real-transition")
        decision = transition.decide_for_plan(plan, "dissolve", window=1.0)
        decided = transition.apply_to_plan(plan, decision)
        data = self.tmp / "real-data"
        with mock.patch.dict(os.environ, {"NEONCLIPPING_ENCODER": "x264"}):
            result = transition.render_transition(
                decided, data_root=data, include_grading=False, include_motion=False
            )
        output = Path(result["output"])
        self.assertTrue(output.is_file())
        self.assertEqual(output.parent.name, "postclip")
        self.assertEqual(hashlib.sha256(self.hard_audio.read_bytes()).hexdigest(), before_hash)
        info = media_probe.probe_media(output)
        self.assertEqual([info.video_width, info.video_height], [160, 288])
        self.assertTrue(info.has_audio)
        self.assertLess(abs(info.duration - 2.0), 0.2)
        self.assertEqual(result["input_has_audio"], result["output_has_audio"])
        self.assertEqual(result["input_resolution"], result["output_resolution"])
        self.assertEqual(result["input_aspect"], result["output_aspect"])
        self.assertIn("xfade=transition=", result["filter_complex"])
        self.assertFalse(result["quality_flags"])
        self.assertTrue(result["full_decode_validated"])
        self.assertGreater(result["elapsed_seconds"], 0)

    def test_real_no_transition_render_is_safe(self):
        plan = engine.new_plan(engine.describe_source(self.continuous), name="no-transition-render")
        none = transition.decide_for_plan(plan, "auto", window=1.0)
        decided = transition.apply_to_plan(plan, none)
        with mock.patch.dict(os.environ, {"NEONCLIPPING_ENCODER": "x264"}):
            result = transition.render_transition(
                decided, data_root=self.tmp / "no-transition-data",
                include_grading=False, include_motion=False,
            )
        self.assertNotIn("xfade=", result["filter_complex"])
        self.assertTrue(Path(result["output"]).is_file())
        self.assertLess(abs(result["output_duration"] - 2.0), 0.2)
        self.assertFalse(result["quality_flags"])

    def test_phase2_phase3_compatibility(self):
        plan = _segmented_plan(engine.describe_source(self.hard), "phase234-compat")
        graded = grade.apply_to_plan(plan, _grade_decision())
        moved = motion.apply_to_plan(graded, _motion_decision())
        decided = transition.apply_to_plan(moved, _decision())
        self.assertEqual(grade.decision_from_plan(decided), _grade_decision())
        self.assertEqual(motion.decision_from_plan(decided), _motion_decision())
        with mock.patch.dict(os.environ, {"NEONCLIPPING_ENCODER": "x264"}):
            result = transition.render_transition(decided, data_root=self.tmp / "compat-data")
        self.assertTrue(result["grading_applied"])
        self.assertTrue(result["motion_applied"])
        self.assertIn("eq=", result["filter_complex"])
        self.assertIn("zoompan=", result["filter_complex"])
        self.assertTrue(Path(result["output"]).is_file())

    def test_phase1_has_no_transition_entry_point(self):
        for name in ("render_transition", "transition_filter", "decide_transition", "analyze_boundary"):
            self.assertFalse(hasattr(engine, name))


if __name__ == "__main__":
    unittest.main()
