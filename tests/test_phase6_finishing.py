"""Focused Phase 6 professional finishing engine tests."""
from __future__ import annotations

import copy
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

import action_effects  # noqa: E402
import cinematic_grade  # noqa: E402
import cinematic_transition  # noqa: E402
import dynamic_motion  # noqa: E402
import media_probe  # noqa: E402
import postclip_engine as engine  # noqa: E402
import storage  # noqa: E402

import professional_finishing as pf  # noqa: E402


DETAIL_FILTER = (
    "color=c=0x606060:s=240x426:r=15:d=3,"
    "drawbox=x=60:y=80:w=120:h=2:color=0xB0B0B0:t=fill,"
    "drawbox=x=60:y=110:w=120:h=2:color=0xB0B0B0:t=fill,"
    "drawbox=x=60:y=140:w=120:h=2:color=0xB0B0B0:t=fill,"
    "drawbox=x=60:y=170:w=120:h=2:color=0xB0B0B0:t=fill,"
    "drawbox=x=60:y=200:w=120:h=2:color=0xB0B0B0:t=fill,"
    "drawbox=x=60:y=230:w=120:h=2:color=0xB0B0B0:t=fill,"
    "drawbox=x=60:y=260:w=120:h=2:color=0xB0B0B0:t=fill"
)
FLAT_FILTER = (
    "color=c=0x404040:s=240x426:r=15:d=3,"
    "drawbox=x=40:y=120:w=160:h=120:color=0xC0C0C0:t=fill"
)
BLOOM_FILTER = (
    "color=c=0x404040:s=240x426:r=15:d=3,"
    "drawbox=x=80:y=160:w=80:h=80:color=0xF8F8F8:t=fill"
)
NOISE_FILTER = "testsrc2=s=240x426:r=15:d=3,noise=alls=18:allf=t"
WHITE_FILTER = "color=c=white:s=240x426:r=15:d=3"
LANDSCAPE_FILTER = "color=c=0x505050:s=320x180:r=15:d=2"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def make_clip(path: Path, video_filter: str, audio: bool = True) -> None:
    command = [
        "ffmpeg", "-hide_banner", "-v", "error", "-y",
        "-f", "lavfi", "-i", video_filter,
    ]
    if audio:
        command += [
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-shortest",
        ]
    else:
        command += ["-map", "0:v"]
    command += ["-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=120)


def make_plan(source: Path, name: str) -> engine.EditPlan:
    return engine.new_plan(engine.describe_source(source), name=name)


def adjustment(kind: str, params: dict | None = None, intensity: float = 0.4) -> pf.FinishingAdjustment:
    defaults = {
        "sharpen": {"radius": 2, "amount": 0.08, "threshold": 8.0},
        "vignette": {"angle": 0.22, "strength": 0.06, "x": 0.5, "y": 0.5},
        "bloom": {"strength": 0.05, "threshold": 0.82, "sigma": 3.0},
        "grain": {"strength": 0.02, "seed": 17},
    }
    return pf.FinishingAdjustment(
        id=f"finishing-1-{kind}", kind=kind, intensity=intensity,
        parameters=dict(params if params is not None else defaults[kind]),
    )


def explicit_decision(
    stats: pf.FinishingStats,
    kinds: tuple[str, ...],
    profile: str = "cinematic",
) -> pf.FinishingDecision:
    items = tuple(adjustment(kind) for kind in kinds)
    decision = pf.FinishingDecision(
        id="finishing-1", profile=profile, enabled=True, rejected=False,
        source_duration=stats.duration, timeline_duration=stats.duration,
        fps=stats.fps, width=stats.width, height=stats.height,
        adjustments=items, reasons=("explicit unit test",),
        analysis=stats.to_dict(), evidence={"stats": stats.to_dict()}, provenance={},
    )
    assert pf.validate_finishing_decision(decision) == ()
    return decision


def base_stats(source: Path, **changes: object) -> pf.FinishingStats:
    values: dict[str, object] = {
        "source": str(source.resolve()), "width": 240, "height": 426,
        "duration": 3.0, "fps": 15.0, "samples": 8, "luma_mean": 100.0,
        "luma_median": 95.0, "luma_std": 20.0, "luma_p05": 60.0,
        "luma_p95": 220.0, "shadow_fraction": 0.0, "highlight_fraction": 0.02,
        "clipped_highlight_fraction": 0.0, "black_frame_fraction": 0.0,
        "saturation_mean": 30.0, "saturation_p95": 90.0, "edge_mean": 0.02,
        "edge_p95": 0.03, "residual_mean": 0.5, "residual_p95": 1.0,
        "corner_activity": 0.0, "bottom_activity": 0.0, "center_activity": 0.02,
        "frame_luma_variability": 0.0, "frame_saturation_variability": 0.0,
        "diff_mean": 0.0, "diff_p95": 0.0,
    }
    values.update(changes)
    return pf.FinishingStats(**values)  # type: ignore[arg-type]


class Phase6EvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p6-evidence-"))
        cls.detail = cls.tmp / "detail.mp4"
        cls.flat = cls.tmp / "flat.mp4"
        cls.bloom = cls.tmp / "bloom.mp4"
        cls.noise = cls.tmp / "noise.mp4"
        cls.white = cls.tmp / "white.mp4"
        cls.small = cls.tmp / "small.mp4"
        make_clip(cls.detail, DETAIL_FILTER)
        make_clip(cls.flat, FLAT_FILTER)
        make_clip(cls.bloom, BLOOM_FILTER)
        make_clip(cls.noise, NOISE_FILTER)
        make_clip(cls.white, WHITE_FILTER)
        make_clip(cls.small, "color=c=0x404040:s=100x100:r=15:d=3")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_stats_validation_and_strict_roundtrip(self):
        stats = pf.analyze_clip(self.detail, samples=8, timeout=30)
        self.assertEqual(pf.validate_finishing_stats(stats), ())
        self.assertEqual(pf.FinishingStats.from_mapping(stats.to_dict()), stats)
        self.assertLessEqual(stats.samples, pf.MAX_SAMPLES)
        payload = stats.to_dict()
        payload["unexpected"] = True
        with self.assertRaises(pf.DecisionError):
            pf.FinishingStats.from_mapping(payload)
        self.assertTrue(pf.validate_finishing_stats(replace(stats, samples=2)))

    def test_analyze_clip_rejects_unsafe_paths_and_samples(self):
        with self.assertRaises(pf.AnalysisError):
            pf.analyze_clip(Path(r"C:\Windows\win.ini"))
        with self.assertRaises(pf.AnalysisError):
            pf.analyze_clip(self.tmp / "missing.mp4")
        for samples in (2, 99, True, float("nan")):
            with self.subTest(samples=samples):
                with self.assertRaises(pf.AnalysisError):
                    pf.analyze_clip(self.detail, samples=samples, timeout=30)

    def test_low_detail_clean_clip_enables_only_sharpen(self):
        stats = pf.analyze_clip(self.detail, samples=8, timeout=30)
        decision = pf.decide_finishing(stats, "clean")
        self.assertTrue(decision.enabled)
        self.assertFalse(decision.rejected)
        self.assertEqual([item.kind for item in decision.adjustments], ["sharpen"])
        self.assertLessEqual(decision.adjustments[0].parameters["amount"], pf.MAX_SHARPEN_AMOUNT)

    def test_noisy_soft_clip_does_not_justify_sharpen(self):
        stats = pf.analyze_clip(self.noise, samples=8, timeout=30)
        decision = pf.decide_finishing(stats, "clean")
        self.assertFalse(decision.enabled)
        self.assertFalse(decision.rejected)
        self.assertEqual(decision.adjustments, ())
        self.assertIn("does not justify", " ".join(decision.reasons))

    def test_cinematic_vignette_requires_quiet_edges(self):
        stats = pf.analyze_clip(self.flat, samples=8, timeout=30)
        decision = pf.decide_finishing(stats, "cinematic")
        self.assertEqual([item.kind for item in decision.adjustments], ["vignette"])
        self.assertAlmostEqual(decision.adjustments[0].parameters["x"], 0.5)
        self.assertLessEqual(decision.adjustments[0].parameters["strength"], pf.MAX_VIGNETTE_STRENGTH)

    def test_cinematic_bloom_requires_unclipped_highlights(self):
        stats = pf.analyze_clip(self.bloom, samples=8, timeout=30)
        decision = pf.decide_finishing(stats, "cinematic")
        self.assertIn("bloom", [item.kind for item in decision.adjustments])
        self.assertLess(stats.clipped_highlight_fraction, 0.02)
        self.assertLessEqual(
            next(item.parameters["strength"] for item in decision.adjustments if item.kind == "bloom"),
            pf.MAX_BLOOM_STRENGTH,
        )

    def test_unsafe_evidence_is_explicitly_rejected(self):
        clipped = pf.decide_finishing(pf.analyze_clip(self.white, samples=8, timeout=30), "cinematic")
        self.assertTrue(clipped.rejected)
        self.assertFalse(clipped.enabled)
        self.assertIn("highlight clipping", " ".join(clipped.reasons))
        small = pf.decide_finishing(pf.analyze_clip(self.small, samples=8, timeout=30), "clean")
        self.assertTrue(small.rejected)
        self.assertIn("too short or too small", " ".join(small.reasons))
        unstable = pf.decide_finishing(base_stats(self.detail, frame_luma_variability=50.0), "clean")
        self.assertTrue(unstable.rejected)
        self.assertIn("unstable", " ".join(unstable.reasons))

    def test_none_profile_and_grain_never_auto_selected(self):
        stats = pf.analyze_clip(self.detail, samples=8, timeout=30)
        none = pf.decide_finishing(stats, "none")
        self.assertFalse(none.enabled)
        self.assertFalse(none.rejected)
        self.assertEqual(none.adjustments, ())
        for profile in ("clean", "cinematic", "action"):
            with self.subTest(profile=profile):
                decision = pf.decide_finishing(stats, profile)
                self.assertNotIn("grain", [item.kind for item in decision.adjustments])

    def test_context_pressure_reduces_and_can_suppress_finishing(self):
        stats = base_stats(self.detail)
        light = pf.decide_finishing(stats, "clean")
        heavy = pf.decide_finishing(
            stats, "clean", pf.FinishingContext(grading_intensity=0.9, effects_intensity=0.8)
        )
        if light.enabled and heavy.enabled:
            self.assertLessEqual(
                heavy.adjustments[0].parameters["amount"],
                light.adjustments[0].parameters["amount"],
            )
        elliptical = pf.decide_finishing(
            base_stats(self.detail, edge_mean=0.119, edge_p95=0.130), "cinematic",
            pf.FinishingContext(
                grading_intensity=0.9, motion_intensity=0.9,
                transition_intensity=0.9, effects_intensity=0.9,
            )
        )
        self.assertFalse(elliptical.enabled)

    def test_provenance_distinguishes_measurement_inference_uncertainty(self):
        stats = pf.analyze_clip(self.detail, samples=8, timeout=30)
        decision = pf.decide_finishing(stats, "clean")
        self.assertEqual(set(decision.provenance), {"measured", "inferred", "uncertain"})
        self.assertTrue(any("frames sampled" in item for item in decision.provenance["measured"]))
        self.assertTrue(any("proxy" in item for item in decision.provenance["uncertain"]))
        self.assertEqual(decision.evidence["context"], pf.FinishingContext().to_dict())


class Phase6ValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p6-validation-"))
        cls.source = cls.tmp / "source.mp4"
        make_clip(cls.source, DETAIL_FILTER)
        cls.stats = pf.analyze_clip(cls.source, samples=8, timeout=30)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_each_adjustment_validates_and_roundtrips(self):
        for kind, item in (
            ("sharpen", adjustment("sharpen")),
            ("vignette", adjustment("vignette")),
            ("bloom", adjustment("bloom")),
            ("grain", adjustment("grain")),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(pf.validate_finishing_adjustment(item), ())
                self.assertEqual(pf.FinishingAdjustment.from_mapping(item.to_dict()), item)

    def test_hostile_parameters_are_rejected(self):
        hostile = (
            adjustment("sharpen", {"radius": 2, "amount": 0.08, "threshold": 8.0, "gamma": 9.0}),
            adjustment("vignette", {"angle": 0.22, "strength": 0.06, "x": 0.9, "y": 0.5}),
            adjustment("bloom", {"strength": 0.05, "threshold": 0.82, "sigma": 10.0}),
            adjustment("grain", {"strength": 0.02, "seed": -1}),
            adjustment("sharpen", {"radius": 2, "amount": float("nan"), "threshold": 8.0}),
            adjustment("sharpen", {"radius": 2, "amount": 0.08, "threshold": 8.0, "setpts": 1.0}),
            adjustment("sharpen", {"radius": 2, "amount": 0.08, "threshold": 8.0, "bad": object()}),
        )
        for item in hostile:
            with self.subTest(kind=item.kind, params=sorted(item.parameters)):
                self.assertTrue(pf.validate_finishing_adjustment(item))
                with self.assertRaises(pf.DecisionError):
                    pf.FinishingAdjustment.from_mapping(item.to_dict())

    def test_decision_validation_rules(self):
        good = explicit_decision(self.stats, ("sharpen",), profile="clean")
        self.assertEqual(pf.validate_finishing_decision(good), ())
        bad_cases = (
            replace(good, adjustments=()),
            replace(good, adjustments=(good.adjustments[0], good.adjustments[0])),
            replace(good, enabled=False),
            replace(good, rejected=True),
            replace(good, profile="none"),
            replace(good, width=241),
            replace(good, adjustments=(adjustment("bloom"),)),
            replace(good, provenance={"made_up": ["x"]}),
        )
        for bad in bad_cases:
            with self.subTest(reason=str(bad)[:80]):
                self.assertTrue(pf.validate_finishing_decision(bad))

    def test_decision_roundtrip_version_and_tamper(self):
        decision = explicit_decision(self.stats, ("sharpen", "vignette"))
        payload = decision.to_dict()
        self.assertEqual(payload["finishing_version"], pf.FINISH_VERSION)
        self.assertEqual(pf.FinishingDecision.from_mapping(payload), decision)
        payload["adjustments"][0]["parameters"]["amount"] = 0.99
        with self.assertRaises(pf.DecisionError):
            pf.FinishingDecision.from_mapping(payload)
        payload = decision.to_dict()
        payload["finishing_version"] = 99
        with self.assertRaises(pf.DecisionError):
            pf.FinishingDecision.from_mapping(payload)

    def test_core_finishing_never_enables_letterbox(self):
        for kinds in (("sharpen",), ("vignette",), ("bloom",), ("grain",)):
            with self.subTest(kinds=kinds):
                core = explicit_decision(self.stats, kinds).core_finishing()
                self.assertTrue(core.enabled)
                self.assertFalse(core.letterbox)
                self.assertTrue(0.0 <= core.grain <= 1.0)
                self.assertTrue(0.0 <= core.halation <= 1.0)
        disabled = replace(explicit_decision(self.stats, ("sharpen",)), enabled=False, adjustments=())
        self.assertFalse(disabled.core_finishing().enabled)

    def test_filters_are_bounded_and_do_not_duplicate_other_phases(self):
        sharpen = explicit_decision(self.stats, ("sharpen",), profile="clean")
        chain = pf.finishing_filter(sharpen)
        self.assertIn("unsharp=5:5:", chain)
        vignette = explicit_decision(self.stats, ("vignette",))
        self.assertIn("vignette=", pf.finishing_filter(vignette))
        self.assertIn("x0=w/2:y0=h/2", pf.finishing_filter(vignette))
        grain = explicit_decision(self.stats, ("grain",))
        self.assertIn("noise=alls=2", pf.finishing_filter(grain))
        bloom = explicit_decision(self.stats, ("bloom",))
        graph, label = pf._build_graph(make_plan(self.source, "graph-plan"), bloom, False, False)
        self.assertIn("lutrgb=", graph)
        self.assertIn("gblur=sigma=", graph)
        self.assertIn("blend=all_mode=screen", graph)
        self.assertEqual(label, "[vfin1]")
        for token in (
            "setpts", "atempo", "xfade", "eq=", "colorbalance", "curves=",
            "zoompan", "minterpolate", "speed", "shake", "fade=", "chroma",
            "rgbshift", "letterbox",
        ):
            self.assertNotIn(token, graph)
        self.assertEqual(pf.finishing_filter(replace(bloom, enabled=False, adjustments=())), "")


class Phase6PlanIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p6-plan-"))
        cls.source = cls.tmp / "source.mp4"
        make_clip(cls.source, DETAIL_FILTER)
        cls.source_hash = sha256(cls.source)
        cls.plan = make_plan(cls.source, "plan-integration")
        cls.stats = pf.analyze_clip(cls.source, samples=8, timeout=30)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_apply_roundtrip_and_metadata_tamper(self):
        decision = pf.decide_finishing(self.stats, "clean")
        attached = pf.apply_to_plan(self.plan, decision)
        self.assertEqual(attached.plan_version, engine.PLAN_VERSION)
        self.assertEqual(engine.validate_plan(attached), ())
        self.assertEqual(pf.decision_from_plan(attached), decision)
        payload = copy.deepcopy(attached.metadata[pf.FINISH_KEY])
        payload["adjustments"][0]["intensity"] = 0.99
        tampered = replace(attached, metadata={**attached.metadata, pf.FINISH_KEY: payload})
        with self.assertRaises(pf.DecisionError):
            pf.decision_from_plan(tampered)
        self.assertEqual(sha256(self.source), self.source_hash)

    def test_preserves_phase2_to_phase5_decisions(self):
        grade_plan = cinematic_grade.apply_to_plan(
            self.plan,
            cinematic_grade.decide_grading(
                cinematic_grade.analyze_clip(self.source, samples=8), "vibrant"
            ),
        )
        motion_plan = dynamic_motion.apply_to_plan(
            grade_plan,
            dynamic_motion.decide_motion(
                dynamic_motion.analyze_clip(self.source, samples=8), "zoom"
            ),
        )
        transition_plan = cinematic_transition.apply_to_plan(
            motion_plan,
            cinematic_transition.decide_for_plan(motion_plan, "dissolve", window=1.0),
        )
        marker = action_effects.EventMarker(
            "hit", 1.5, "impact", 0.95, "verified", "verified marker"
        )
        effects_plan = action_effects.apply_to_plan(
            transition_plan,
            action_effects.decide_for_plan(transition_plan, "impact", markers=[marker]),
        )
        decision = pf.decide_for_plan(effects_plan, "clean", stats=self.stats)
        attached = pf.apply_to_plan(effects_plan, decision)
        self.assertEqual(engine.validate_plan(attached), ())
        self.assertEqual(
            cinematic_grade.decision_from_plan(attached),
            cinematic_grade.decision_from_plan(grade_plan),
        )
        self.assertEqual(
            dynamic_motion.decision_from_plan(attached),
            dynamic_motion.decision_from_plan(motion_plan),
        )
        self.assertEqual(
            cinematic_transition.decision_from_plan(attached),
            cinematic_transition.decision_from_plan(transition_plan),
        )
        self.assertEqual(
            action_effects.decision_from_plan(attached),
            action_effects.decision_from_plan(effects_plan),
        )
        self.assertEqual(pf.decision_from_plan(attached), decision)
        self.assertEqual(sha256(self.source), self.source_hash)

    def test_no_automatic_entry_points_or_routes(self):
        for name in (
            "render_finishing", "decide_finishing", "finishing_filter", "analyze_clip",
            "router", "apply_finishing", "build_filter",
        ):
            self.assertFalse(hasattr(engine, name))
        for name in ("router", "register_routes", "job", "cli"):
            self.assertFalse(hasattr(pf, name))
        self.assertEqual(pf.FINISH_VERSION, 1)
        self.assertEqual(pf.FINISH_KEY, "postclip_finishing")

    def test_stats_source_dimension_and_fps_cross_checks(self):
        other = self.tmp / "other.mp4"
        shutil.copy2(self.source, other)
        with self.assertRaises(pf.DecisionError):
            pf.decide_for_plan(self.plan, "clean", stats=base_stats(other))
        with self.assertRaises(pf.DecisionError):
            pf.decide_for_plan(self.plan, "clean", stats=replace(self.stats, width=320))
        with self.assertRaises(pf.DecisionError):
            pf.decide_for_plan(self.plan, "clean", stats=replace(self.stats, fps=30.0))
        decision = pf.decide_for_plan(self.plan, "clean", stats=self.stats)
        self.assertAlmostEqual(decision.timeline_duration, 3.0, places=2)


class Phase6RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder_before = os.environ.get("NEONCLIPPING_ENCODER")
        os.environ["NEONCLIPPING_ENCODER"] = "x264"
        cls.tmp = Path(tempfile.mkdtemp(dir=storage.TMP_ROOT, prefix="p6-render-"))
        cls.detail = cls.tmp / "detail.mp4"
        cls.flat = cls.tmp / "flat.mp4"
        cls.bloom = cls.tmp / "bloom.mp4"
        cls.white = cls.tmp / "white.mp4"
        cls.landscape = cls.tmp / "landscape.mp4"
        make_clip(cls.detail, DETAIL_FILTER)
        make_clip(cls.flat, FLAT_FILTER)
        make_clip(cls.bloom, BLOOM_FILTER)
        make_clip(cls.white, WHITE_FILTER)
        make_clip(cls.landscape, LANDSCAPE_FILTER, audio=False)
        cls.hashes = {path.name: sha256(path) for path in cls.tmp.glob("*.mp4")}
        cls.data_root = cls.tmp / "data"
        cls.detail_plan = make_plan(cls.detail, "detail-plan")
        cls.flat_plan = make_plan(cls.flat, "flat-plan")
        cls.bloom_plan = make_plan(cls.bloom, "bloom-plan")
        cls.white_plan = make_plan(cls.white, "white-plan")
        cls.landscape_plan = make_plan(cls.landscape, "landscape-plan")
        cls.detail_stats = pf.analyze_clip(cls.detail, samples=8, timeout=30)
        cls.flat_stats = pf.analyze_clip(cls.flat, samples=8, timeout=30)
        cls.bloom_stats = pf.analyze_clip(cls.bloom, samples=8, timeout=30)
        cls.landscape_stats = pf.analyze_clip(cls.landscape, samples=8, timeout=30)

    @classmethod
    def tearDownClass(cls):
        if cls.encoder_before is None:
            os.environ.pop("NEONCLIPPING_ENCODER", None)
        else:
            os.environ["NEONCLIPPING_ENCODER"] = cls.encoder_before
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def render(self, plan: engine.EditPlan, decision: pf.FinishingDecision, name: str, **kwargs):
        attached = pf.apply_to_plan(plan, decision)
        return pf.render_finishing(
            attached, output_name=name, data_root=self.data_root, timeout=120, **kwargs
        )

    def assert_integrity(
        self, result: dict, source: Path, duration: float, audio: bool,
        size: tuple[int, int] = (240, 426),
    ):
        output = Path(result["output"])
        self.assertTrue(output.is_file())
        self.assertIn("postclip", output.parts)
        self.assertEqual(sha256(source), self.hashes[source.name])
        info = media_probe.probe_media(output)
        self.assertTrue(info.has_video)
        self.assertEqual(info.has_audio, audio)
        self.assertAlmostEqual(info.duration, duration, delta=0.15)
        self.assertEqual((info.video_width, info.video_height), size)
        self.assertEqual(info.video_width % 2, 0)
        self.assertEqual(info.video_height % 2, 0)
        self.assertTrue(result["full_decode_validated"])
        self.assertEqual(result["quality_flags"], [])
        self.assertEqual(result["input_aspect"], result["output_aspect"])
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_render_none_is_real_passthrough(self):
        decision = pf.decide_finishing(self.detail_stats, "none")
        result = self.render(self.detail_plan, decision, "finishing-none")
        self.assertFalse(result["finishing_applied"])
        self.assertEqual(result["finishing_filter"], "")
        self.assertNotIn("unsharp=", result["filter_complex"])
        self.assert_integrity(result, self.detail, 3.0, True)

    def test_render_sharpen_real(self):
        decision = pf.decide_finishing(self.detail_stats, "clean")
        self.assertIn("sharpen", [item.kind for item in decision.adjustments])
        result = self.render(self.detail_plan, decision, "finishing-sharpen")
        self.assertIn("unsharp=", result["filter_complex"])
        self.assertTrue(result["finishing_applied"])
        self.assert_integrity(result, self.detail, 3.0, True)

    def test_render_vignette_real(self):
        decision = pf.decide_finishing(self.flat_stats, "cinematic")
        self.assertIn("vignette", [item.kind for item in decision.adjustments])
        result = self.render(self.flat_plan, decision, "finishing-vignette")
        self.assertIn("vignette=", result["filter_complex"])
        self.assert_integrity(result, self.flat, 3.0, True)

    def test_render_bloom_real(self):
        decision = pf.decide_finishing(self.bloom_stats, "cinematic")
        kinds = [item.kind for item in decision.adjustments]
        self.assertIn("bloom", kinds)
        result = self.render(self.bloom_plan, decision, "finishing-bloom")
        self.assertIn("lutrgb=", result["filter_complex"])
        self.assertIn("blend=all_mode=screen", result["filter_complex"])
        self.assert_integrity(result, self.bloom, 3.0, True)

    def test_render_combined_cinematic_real(self):
        decision = pf.decide_finishing(self.detail_stats, "cinematic")
        self.assertIn("sharpen", [item.kind for item in decision.adjustments])
        self.assertIn("vignette", [item.kind for item in decision.adjustments])
        result = self.render(self.detail_plan, decision, "finishing-combined")
        self.assertIn("unsharp=", result["filter_complex"])
        self.assertIn("vignette=", result["filter_complex"])
        self.assert_integrity(result, self.detail, 3.0, True)

    def test_render_explicit_grain_real(self):
        decision = explicit_decision(self.flat_stats, ("grain",))
        result = self.render(self.flat_plan, decision, "finishing-grain")
        self.assertIn("noise=alls=", result["filter_complex"])
        self.assertEqual(result["expected_grain_strength"], 0.02)
        self.assert_integrity(result, self.flat, 3.0, True)

    def test_render_landscape_without_audio_real(self):
        decision = pf.decide_finishing(self.landscape_stats, "none")
        result = self.render(self.landscape_plan, decision, "finishing-no-audio")
        self.assert_integrity(result, self.landscape, 2.0, False, size=(320, 180))

    def test_render_with_grading_and_motion_real(self):
        grade_plan = cinematic_grade.apply_to_plan(
            self.detail_plan,
            cinematic_grade.decide_grading(
                cinematic_grade.analyze_clip(self.detail, samples=8), "vibrant"
            ),
        )
        motion_plan = dynamic_motion.apply_to_plan(
            grade_plan,
            dynamic_motion.decide_motion(
                dynamic_motion.analyze_clip(self.detail, samples=8), "zoom"
            ),
        )
        decision = pf.decide_for_plan(motion_plan, "clean", stats=self.detail_stats)
        result = self.render(motion_plan, decision, "finishing-compat")
        self.assertTrue(result["grading_applied"])
        self.assertTrue(result["motion_applied"])
        self.assertIn("eq=", result["filter_complex"])
        self.assertIn("zoompan=", result["filter_complex"])
        self.assert_integrity(result, self.detail, 3.0, True)

    def test_rejected_decision_refuses_render(self):
        decision = pf.decide_finishing(pf.analyze_clip(self.white, samples=8, timeout=30), "cinematic")
        self.assertTrue(decision.rejected)
        with self.assertRaises(pf.RenderError):
            self.render(self.white_plan, decision, "finishing-rejected")
        self.assertFalse((engine.output_root(self.data_root) / "finishing-rejected.mp4").exists())
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_forced_render_failure_cleans_partial(self):
        decision = pf.decide_finishing(self.detail_stats, "clean")
        attached = pf.apply_to_plan(self.detail_plan, decision)
        real_run = pf.subprocess.run

        def failing(command, *args, **kwargs):
            if "-filter_complex" in command:
                return subprocess.CompletedProcess(command, 1, "", "forced render failure")
            return real_run(command, *args, **kwargs)

        with mock.patch.object(pf.subprocess, "run", side_effect=failing):
            with self.assertRaises(pf.RenderError):
                pf.render_finishing(
                    attached, output_name="finishing-forced-failure", data_root=self.data_root
                )
        self.assertFalse((engine.output_root(self.data_root) / "finishing-forced-failure.mp4").exists())
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_hostile_probe_cleans_partial(self):
        decision = pf.decide_finishing(self.detail_stats, "clean")
        attached = pf.apply_to_plan(self.detail_plan, decision)
        real_probe = pf.media_probe.probe_media

        def hostile_probe(path, *args, **kwargs):
            info = real_probe(path, *args, **kwargs)
            if ".partial.mp4" in Path(path).name:
                return replace(info, video_width=info.video_width + 2)
            return info

        with mock.patch.object(pf.media_probe, "probe_media", side_effect=hostile_probe):
            with self.assertRaises(pf.RenderError):
                pf.render_finishing(
                    attached, output_name="finishing-hostile-probe", data_root=self.data_root
                )
        self.assertFalse((engine.output_root(self.data_root) / "finishing-hostile-probe.mp4").exists())
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))

    def test_output_paths_and_missing_source_are_rejected(self):
        decision = pf.decide_finishing(self.detail_stats, "clean")
        attached = pf.apply_to_plan(self.detail_plan, decision)
        with self.assertRaises(engine.OutputSafetyError):
            pf.render_finishing(attached, output_name="../escape", data_root=self.data_root)
        missing = replace(
            attached, source=replace(attached.source, path=str(self.tmp / "missing.mp4"))
        )
        with self.assertRaises(engine.PlanError):
            pf.render_finishing(missing, decision=decision, output_name="finishing-missing", data_root=self.data_root)
        source_copy = engine.output_root(self.data_root) / "source-copy.mp4"
        source_copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.detail, source_copy)
        copied_plan = make_plan(source_copy, "copied-plan")
        copied_decision = pf.decide_finishing(pf.analyze_clip(source_copy, samples=8, timeout=30), "none")
        with self.assertRaises(engine.OutputSafetyError):
            pf.render_finishing(copied_plan, decision=copied_decision, output_name="source-copy", data_root=self.data_root)
        self.assertEqual(sha256(self.detail), self.hashes[self.detail.name])
        self.assertFalse(list(engine.output_root(self.data_root).glob("*.partial.mp4")))


if __name__ == "__main__":
    unittest.main()
