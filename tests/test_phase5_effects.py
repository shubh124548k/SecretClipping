"""Focused Phase 5 action-aware effects engine tests."""
from __future__ import annotations

import copy
import hashlib
import importlib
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

import action_effects as fx
import cinematic_grade
import cinematic_transition
import dynamic_motion
import media_probe
import postclip_engine as engine
import storage


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_clip(path: Path) -> None:
    subprocess.run([
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", "color=c=red:s=160x288:d=2:r=15",
        "-f", "lavfi", "-i", "color=c=blue:s=160x288:d=2:r=15",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map", "[v]", "-map", "2:a:0", "-c:v", "libx264",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path),
    ], check=True, capture_output=True, text=True, timeout=120)


def make_plan(source: Path, name: str, split: bool = False) -> engine.EditPlan:
    plan = engine.new_plan(engine.describe_source(source), name=name)
    if not split:
        return plan
    first = replace(
        plan.timeline[0], id="first", start=0.0, end=2.0,
        source_start=0.0, source_end=2.0, label="first",
    )
    second = engine.TimelineSegment("second", 2.0, 4.0, 2.0, 4.0, "second")
    return replace(plan, timeline=(first, second))


def candidate(
    name: str = "hit", time: float = 2.0, confidence: float = 0.95,
    sources: tuple[str, ...] = ("verified",), verified: bool = True,
    audio_score: float = 0.0, visual_score: float = 0.0,
    kind: str = "impact",
) -> fx.EventCandidate:
    return fx.EventCandidate(
        name, time, confidence, kind, sources, verified,
        audio_score, visual_score, ("unit evidence",),
    )


def evidence(
    candidates: tuple[fx.EventCandidate, ...] = (),
    markers: tuple[fx.EventMarker, ...] = (),
    center: float = 2.0,
) -> fx.EventEvidence:
    start = max(0.0, min(center - 0.6, 2.8))
    return fx.EventEvidence(
        source="source.mp4", duration=4.0, fps=15.0, width=160, height=288,
        timeline_duration=4.0, window=1.2, window_start=start,
        window_end=start + 1.2, samples=12, audio_present=True,
        audio_rms_mean=0.1, audio_rms_p95=0.2, audio_flux_mean=0.01,
        audio_flux_p95=0.02, visual_diff_mean=5.0, visual_diff_p95=10.0,
        markers=markers, candidates=candidates, notes=(),
    )


def parameters(kind: str, factor: float = 0.75) -> dict:
    if kind == "impact":
        return {"scale": 1.025}
    if kind == "shake":
        return {"amplitude": 0.004, "scale": 1.015, "frequency": 5.5}
    if kind == "punch":
        return {"scale": 1.035}
    if kind == "speed_ramp":
        return {"factor": factor, "profile": "slowdown" if factor < 1.0 else "acceleration"}
    return {"color": "white"}


def spec(
    kind: str, *, name: str | None = None, params: dict | None = None,
    duration: float | None = None, start: float | None = None,
    sources: tuple[str, ...] = ("verified",), confidence: float = 0.95,
) -> fx.EffectSpec:
    defaults = {
        "impact": 0.28, "flash": 0.14, "shake": 0.30,
        "punch": 0.46, "speed_ramp": 0.60,
    }
    length = float(duration if duration is not None else defaults[kind])
    begin = float(start if start is not None else 2.0 - length / 2.0)
    end = begin + length
    return fx.EffectSpec(
        id=name or f"effects-1-{kind}", kind=kind,
        source_start=begin, source_end=end,
        timeline_start=begin - 1.4, timeline_end=end - 1.4,
        duration=length, intensity=0.4, easing="ease_in_out",
        event_id="hit", confidence=confidence, sources=sources,
        parameters=parameters(kind) if params is None else dict(params), enabled=True,
    )


def decision(
    effects: tuple[fx.EffectSpec, ...], *, profile: str = "impact",
    enabled: bool = True, rejected: bool = False,
) -> fx.EffectsDecision:
    return fx.EffectsDecision(
        id="effects-1", profile=profile, enabled=enabled, rejected=rejected,
        source_duration=4.0, timeline_duration=4.0, fps=15.0,
        width=160, height=288, window=1.2, window_start=1.4, window_end=2.6,
        effects=effects, reasons=("unit test",),
        analysis={"candidate_count": 1}, evidence={"notes": []},
    )


class Phase5EvidenceTests(unittest.TestCase):
    def test_event_marker_validation_and_roundtrip(self):
        marker = fx.EventMarker("hit", 2.0, "impact", 0.95, "verified", "verified marker")
        self.assertEqual(fx.validate_event_marker(marker), ())
        restored = fx.EventMarker.from_mapping(marker.to_dict())
        self.assertEqual(restored, marker)
        bad = replace(marker, confidence=1.5, source="guessed")
        self.assertTrue(fx.validate_event_marker(bad))
        payload = marker.to_dict()
        payload["unexpected"] = True
        with self.assertRaises(fx.DecisionError):
            fx.EventMarker.from_mapping(payload)

    def test_event_candidate_uncertainty_and_roundtrip(self):
        audio_only = candidate("audio-1", 2.0, 0.55, ("audio",), False, 0.8, 0.0, "unknown")
        self.assertEqual(fx.validate_event_candidate(audio_only), ())
        self.assertEqual(fx.EventCandidate.from_mapping(audio_only.to_dict()), audio_only)
        false_verified = replace(audio_only, verified=True)
        self.assertIn("verified source", " ".join(fx.validate_event_candidate(false_verified)))

    def test_audio_peak_alone_cannot_justify_effect(self):
        audio_only = candidate("audio-1", 2.0, 0.60, ("audio",), False, 0.9, 0.0, "unknown")
        result = fx.decide_effects(evidence((audio_only,)), "impact")
        self.assertFalse(result.enabled)
        self.assertTrue(result.rejected)
        self.assertIn("audio peaks", " ".join(result.reasons))

    def test_no_evidence_and_off_profile_return_none(self):
        empty = fx.decide_effects(evidence(), "auto")
        self.assertFalse(empty.enabled)
        self.assertFalse(empty.rejected)
        self.assertEqual(empty.effects, ())
        off = fx.decide_effects(evidence((candidate(),)), "off")
        self.assertFalse(off.enabled)
        self.assertEqual(off.profile, "off")

    def test_verified_marker_is_selected_over_audio_peak(self):
        verified = candidate()
        audio = candidate("audio-1", 2.1, 0.60, ("audio",), False, 0.9, 0.0, "unknown")
        result = fx.decide_effects(evidence((audio, verified)), "auto")
        self.assertTrue(result.enabled)
        self.assertEqual(result.analysis["selected_candidate"]["id"], "hit")

    def test_analyze_events_centers_window_on_verified_marker(self):
        base = tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p5-evidence-")
        self.addCleanup(shutil.rmtree, base, True)
        source = Path(base) / "source.mp4"
        make_clip(source)
        marker = fx.EventMarker("late-hit", 3.0, "impact", 0.95, "verified", "verified marker")
        measured = fx.analyze_events(source, markers=[marker], window=1.2)
        self.assertAlmostEqual(measured.window_start, 2.4, places=2)
        self.assertAlmostEqual(measured.window_end, 3.6, places=2)
        self.assertEqual(fx.EventEvidence.from_mapping(measured.to_dict()).markers, (marker,))


class Phase5DecisionValidationTests(unittest.TestCase):
    def test_impact_decision_is_bounded_and_filter_is_safe(self):
        built = decision((spec("impact"),))
        self.assertEqual(fx.validate_effect_decision(built), ())
        core = built.core_effects()
        self.assertEqual(len(core), 1)
        self.assertEqual(core[0].kind, "impact")
        chain = fx.effect_filter(built, 15.0)
        self.assertIn("zoompan=", chain)
        for token in ("setpts", "atempo", "xfade", "minterpolate", "tblend", "tmix", "boxblur", "speed"):
            self.assertNotIn(token, chain)

    def test_flash_safety_validation(self):
        flash = decision((spec("flash"),), profile="combined")
        self.assertEqual(fx.validate_effect_decision(flash), ())
        too_long = replace(spec("flash"), duration=0.30, source_end=2.23, timeline_end=0.83)
        self.assertIn("duration", " ".join(fx.validate_effect_decision(decision((too_long,), profile="combined"))))
        duplicate = replace(spec("flash"), id="effects-1-flash-2")
        self.assertIn("only one flash", " ".join(fx.validate_effect_decision(decision((spec("flash"), duplicate), profile="combined"))))
        mixed = decision((spec("flash"), spec("speed_ramp")), profile="combined")
        self.assertIn("cannot be combined", " ".join(fx.validate_effect_decision(mixed)))

    def test_shake_validation_and_crop_margin(self):
        good = decision((spec("shake"),), profile="shake")
        self.assertEqual(fx.validate_effect_decision(good), ())
        high = decision((spec("shake", params={"amplitude": 0.02, "scale": 1.045, "frequency": 5.5}),), profile="shake")
        self.assertIn("amplitude", " ".join(fx.validate_effect_decision(high)))
        narrow = decision((spec("shake", params={"amplitude": 0.008, "scale": 1.010, "frequency": 5.5}),), profile="shake")
        self.assertIn("crop margin", " ".join(fx.validate_effect_decision(narrow)))
        none = decision((), profile="off", enabled=False)
        self.assertEqual(fx.validate_effect_decision(none), ())
        self.assertEqual(fx.effect_filter(none, 15.0), "")

    def test_punch_validation(self):
        good = decision((spec("punch"),), profile="punch")
        self.assertEqual(fx.validate_effect_decision(good), ())
        too_strong = decision((spec("punch", params={"scale": 1.12}),), profile="punch")
        self.assertIn("scale", " ".join(fx.validate_effect_decision(too_strong)))
        too_long = replace(spec("punch"), duration=0.90, source_end=2.45, timeline_end=1.05)
        self.assertIn("duration", " ".join(fx.validate_effect_decision(decision((too_long,), profile="punch"))))

    def test_speed_factor_validation(self):
        good = decision((spec("speed_ramp", params={"factor": 0.75, "profile": "slowdown"}),), profile="slowdown")
        self.assertEqual(fx.validate_effect_decision(good), ())
        for factor in (1.03, 1.50, 0.05):
            params = {"factor": factor, "profile": "acceleration" if factor > 1.0 else "slowdown"}
            issues = fx.validate_effect_decision(decision((spec("speed_ramp", params=params),), profile="acceleration"))
            self.assertTrue(issues)
        wrong_kind = decision((spec("impact", params={"scale": 1.025, "factor": 0.75}),))
        self.assertIn("only valid on speed ramps", " ".join(fx.validate_effect_decision(wrong_kind)))

    def test_speed_ramp_placeholder_and_phase1_gate(self):
        ramp = decision((spec("speed_ramp", params={"factor": 0.75, "profile": "slowdown"}),), profile="slowdown")
        core_speed = ramp.core_speed()
        self.assertEqual(len(core_speed), 1)
        self.assertFalse(core_speed[0].enabled)
        self.assertAlmostEqual(core_speed[0].factor, 1.0)
        base = tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p5-speed-")
        self.addCleanup(shutil.rmtree, base, True)
        source = Path(base) / "source.mp4"
        make_clip(source)
        plan = fx.apply_to_plan(make_plan(source, "speed-plan"), ramp)
        self.assertEqual(engine.validate_plan(plan), ())
        bad_plan = replace(
            plan,
            decisions=replace(
                plan.decisions,
                speed=(engine.SpeedRamp("forced-speed", 1.0, 2.0, factor=0.75, enabled=True),),
            ),
        )
        self.assertIn("future authorized phase", " ".join(engine.validate_plan(bad_plan)))

    def test_time_range_validation(self):
        outside_window = replace(spec("impact"), source_end=2.8)
        self.assertIn("proof window", " ".join(fx.validate_effect_decision(decision((outside_window,)))))
        outside_timeline = replace(spec("impact"), timeline_end=5.0)
        self.assertIn("timeline", " ".join(fx.validate_effect_decision(decision((outside_timeline,)))))
        mismatch = replace(spec("impact"), duration=0.50)
        self.assertIn("duration", " ".join(fx.validate_effect_decision(decision((mismatch,)))))

    def test_combination_validation(self):
        impact = spec("impact")
        shake = spec("shake")
        punch = spec("punch")
        self.assertEqual(fx.validate_effect_decision(decision((impact, shake), profile="combined")), ())
        self.assertIn("cannot be combined", " ".join(fx.validate_effect_decision(decision((impact, punch), profile="combined"))))
        self.assertIn("cannot be combined", " ".join(fx.validate_effect_decision(decision((punch, shake), profile="combined"))))
        self.assertIn("too many spatial", " ".join(fx.validate_effect_decision(decision((impact, shake, punch), profile="combined"))))

    def test_expected_duration_and_speed_is_render_only(self):
        slowdown = decision((spec("speed_ramp", params={"factor": 0.75, "profile": "slowdown"}),), profile="slowdown")
        acceleration = decision((spec("speed_ramp", params={"factor": 1.25, "profile": "acceleration"}),), profile="acceleration")
        self.assertAlmostEqual(fx.expected_duration(slowdown), 1.4, places=2)
        self.assertAlmostEqual(fx.expected_duration(acceleration), 1.08, places=2)
        self.assertEqual(fx.effect_filter(slowdown, 15.0), "")


class Phase5PlanIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p5-plan-"))
        cls.source = cls.tmp / "source.mp4"
        make_clip(cls.source)
        cls.source_hash = sha256(cls.source)
        cls.plan = make_plan(cls.source, "plan-integration")
        cls.marker = fx.EventMarker("hit", 2.0, "impact", 0.95, "verified", "verified marker")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_apply_roundtrip_and_metadata_tamper(self):
        built = fx.decide_for_plan(self.plan, "impact", markers=[self.marker])
        attached = fx.apply_to_plan(self.plan, built)
        self.assertEqual(attached.plan_version, 1)
        self.assertEqual(engine.validate_plan(attached), ())
        read_back = fx.decision_from_plan(attached)
        self.assertEqual(read_back, built)
        payload = copy.deepcopy(attached.metadata[fx.EFFECT_KEY])
        payload["effects"][0]["intensity"] = 0.99
        tampered = replace(attached, metadata={**attached.metadata, fx.EFFECT_KEY: payload})
        with self.assertRaises(fx.DecisionError):
            fx.decision_from_plan(tampered)

    def test_preserves_phase1_2_3_4_decisions(self):
        plan = make_plan(self.source, "compat-plan", split=True)
        grade_plan = cinematic_grade.apply_to_plan(
            plan, cinematic_grade.decide_grading(cinematic_grade.analyze_clip(self.source), "vibrant")
        )
        motion_plan = dynamic_motion.apply_to_plan(
            grade_plan, dynamic_motion.decide_motion(dynamic_motion.analyze_clip(self.source), "zoom")
        )
        transition_plan = cinematic_transition.apply_to_plan(
            motion_plan,
            cinematic_transition.decide_for_plan(motion_plan, "dissolve", window=1.0),
        )
        marker = fx.EventMarker("late-hit", 3.0, "impact", 0.95, "verified", "verified marker")
        built = fx.decide_for_plan(transition_plan, "impact", markers=[marker], window=1.2)
        self.assertTrue(built.enabled)
        attached = fx.apply_to_plan(transition_plan, built)
        self.assertEqual(engine.validate_plan(attached), ())
        self.assertEqual(cinematic_grade.decision_from_plan(attached), cinematic_grade.decision_from_plan(grade_plan))
        self.assertEqual(dynamic_motion.decision_from_plan(attached), dynamic_motion.decision_from_plan(motion_plan))
        self.assertEqual(cinematic_transition.decision_from_plan(attached), cinematic_transition.decision_from_plan(transition_plan))
        self.assertEqual(fx.decision_from_plan(attached), built)
        self.assertEqual(sha256(self.source), self.source_hash)

    def test_effect_outside_covered_timeline_rejected(self):
        built = decision((spec("impact", name="outside", start=4.2),))
        attached_spec = replace(built.effects[0], timeline_start=4.2, timeline_end=4.48)
        invalid = decision((attached_spec,))
        with self.assertRaises(fx.DecisionError):
            fx.apply_to_plan(self.plan, invalid)

    def test_no_effect_entry_points_in_phase1_or_routes(self):
        for name in ("render_effects", "effect_filter", "decide_effects", "analyze_events", "attach", "router"):
            self.assertFalse(hasattr(engine, name))
        self.assertFalse(hasattr(fx, "router"))
        reloaded = importlib.reload(fx)
        self.assertEqual(reloaded.EFFECT_VERSION, 1)


class Phase5RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder_before = os.environ.get("NEONCLIPPING_ENCODER")
        os.environ["NEONCLIPPING_ENCODER"] = "x264"
        cls.tmp = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p5-render-"))
        cls.source = cls.tmp / "source.mp4"
        make_clip(cls.source)
        cls.source_hash = sha256(cls.source)
        cls.plan = make_plan(cls.source, "render-plan")
        cls.marker = fx.EventMarker("hit", 2.0, "impact", 0.95, "verified", "verified marker")
        cls.data_root = cls.tmp / "data"

    @classmethod
    def tearDownClass(cls):
        if cls.encoder_before is None:
            os.environ.pop("NEONCLIPPING_ENCODER", None)
        else:
            os.environ["NEONCLIPPING_ENCODER"] = cls.encoder_before
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def render(self, built: fx.EffectsDecision, name: str, **kwargs):
        attached = fx.apply_to_plan(self.plan, built)
        result = fx.render_effects(
            attached, output_name=name, data_root=self.data_root, timeout=120, **kwargs
        )
        return result

    def assert_integrity(self, result: dict, expected_duration: float):
        output = Path(result["output"])
        self.assertTrue(output.is_file())
        self.assertIn("postclip", output.parts)
        self.assertEqual(sha256(self.source), self.source_hash)
        info = media_probe.probe_media(output)
        self.assertTrue(info.has_video)
        self.assertTrue(info.has_audio)
        self.assertEqual((info.video_width, info.video_height), (160, 288))
        self.assertAlmostEqual(info.video_frame_rate, 15.0, places=1)
        self.assertLess(abs(info.duration - expected_duration), 0.16)
        self.assertTrue(result["full_decode_validated"])
        self.assertEqual(result["quality_flags"], [])
        self.assertEqual(result["input_aspect"], result["output_aspect"])
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_render_no_effect_real(self):
        built = fx.decide_for_plan(self.plan, "off", markers=[self.marker])
        result = self.render(built, "effect-off")
        self.assertEqual(result["effect_filter"], "")
        self.assertNotIn("zoompan=", result["filter_complex"])
        self.assert_integrity(result, result["expected_duration"])

    def test_render_impact_real(self):
        built = fx.decide_for_plan(self.plan, "impact", markers=[self.marker])
        result = self.render(built, "effect-impact")
        self.assertIn("zoompan=", result["filter_complex"])
        self.assertEqual([item.kind for item in built.effects], ["impact"])
        self.assert_integrity(result, result["expected_duration"])

    def test_render_speed_ramps_real(self):
        for profile, factor, expected in (("slowdown", 0.75, 1.40), ("acceleration", 1.25, 1.08)):
            with self.subTest(profile=profile):
                built = fx.decide_for_plan(self.plan, profile, markers=[self.marker])
                result = self.render(built, f"effect-{profile}")
                self.assertIn("setpts=", result["filter_complex"])
                self.assertIn(f"atempo={factor:.8f}", result["filter_complex"])
                self.assertAlmostEqual(fx.expected_duration(built), expected, places=2)
                self.assert_integrity(result, expected)

    def test_render_combined_flash_real(self):
        combined = candidate(
            "combined-hit", 2.0, 0.95, ("verified", "audio", "visual"), True, 0.75, 0.75, "impact"
        )
        measured = replace(
            fx.analyze_events(self.source, markers=[self.marker], window=1.2),
            candidates=(combined,),
        )
        built = fx.decide_effects(measured, "combined")
        self.assertIn("flash", [item.kind for item in built.effects])
        result = self.render(built, "effect-combined")
        self.assertIn("fade=t=in", result["effect_filter"])
        self.assert_integrity(result, result["expected_duration"])

    def test_render_with_grading_and_motion_real(self):
        grade_plan = cinematic_grade.apply_to_plan(
            self.plan, cinematic_grade.decide_grading(cinematic_grade.analyze_clip(self.source), "vibrant")
        )
        motion_plan = dynamic_motion.apply_to_plan(
            grade_plan, dynamic_motion.decide_motion(dynamic_motion.analyze_clip(self.source), "zoom")
        )
        built = fx.decide_for_plan(motion_plan, "impact", markers=[self.marker])
        attached = fx.apply_to_plan(motion_plan, built)
        result = fx.render_effects(
            attached, output_name="effect-compat", data_root=self.data_root, timeout=120
        )
        self.assertIn("eq=", result["filter_complex"])
        self.assertIn("zoompan=", result["filter_complex"])
        self.assert_integrity(result, result["expected_duration"])

    def test_render_failure_cleans_partial(self):
        built = fx.decide_for_plan(self.plan, "impact", markers=[self.marker])
        attached = fx.apply_to_plan(self.plan, built)
        real_run = fx.subprocess.run

        def failing(command, *args, **kwargs):
            if "-filter_complex" in command:
                return subprocess.CompletedProcess(command, 1, "", "forced render failure")
            return real_run(command, *args, **kwargs)

        with mock.patch.object(fx.subprocess, "run", side_effect=failing):
            with self.assertRaises(fx.RenderError):
                fx.render_effects(attached, output_name="effect-forced-failure", data_root=self.data_root)
        output = engine.output_root(self.data_root) / "effect-forced-failure.mp4"
        self.assertFalse(output.exists())
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_render_probe_validation_cleans_partial(self):
        built = fx.decide_for_plan(self.plan, "impact", markers=[self.marker])
        attached = fx.apply_to_plan(self.plan, built)
        real_probe = fx.media_probe.probe_media

        def hostile_probe(path, *args, **kwargs):
            info = real_probe(path, *args, **kwargs)
            if ".partial.mp4" in Path(path).name:
                return replace(info, video_width=info.video_width + 2)
            return info

        with mock.patch.object(fx.media_probe, "probe_media", side_effect=hostile_probe):
            with self.assertRaises(fx.RenderError):
                fx.render_effects(attached, output_name="effect-hostile-probe", data_root=self.data_root)
        output = engine.output_root(self.data_root) / "effect-hostile-probe.mp4"
        self.assertFalse(output.exists())
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_output_paths_and_missing_source_are_rejected(self):
        built = fx.decide_for_plan(self.plan, "impact", markers=[self.marker])
        attached = fx.apply_to_plan(self.plan, built)
        with self.assertRaises(engine.OutputSafetyError):
            fx.render_effects(attached, output_name="../escape", data_root=self.data_root)
        missing = replace(attached, source=replace(attached.source, path=str(self.tmp / "missing.mp4")))
        with self.assertRaises(engine.PlanError):
            fx.render_effects(missing, decision=built, output_name="effect-missing", data_root=self.data_root)
        source_copy = engine.output_root(self.data_root) / "source-copy.mp4"
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.source, source_copy)
        copied_plan = fx.apply_to_plan(make_plan(source_copy, "copied-plan"), built)
        with self.assertRaises(engine.OutputSafetyError):
            fx.render_effects(copied_plan, output_name="source-copy", data_root=self.data_root)
        self.assertEqual(sha256(self.source), self.source_hash)


if __name__ == "__main__":
    unittest.main()
