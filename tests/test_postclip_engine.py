"""Focused checks for the isolated Phase 1 post-clip editing foundation."""
from __future__ import annotations

import importlib
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI

import postclip_engine as engine
import storage


def _source(tmp: str | Path | None = None, duration: float = 4.0, **overrides):
    """Create a fake generated clip descriptor; no media decoding is involved."""
    if tmp is not None:
        path = Path(tmp) / "generated-clip.mp4"
        path.write_bytes(b"not-real-media")
    else:
        path = Path(storage.TMP_ROOT) / "postclip-foundation-test.mp4"
    values = {
        "id": "clip-test",
        "path": str(path.resolve()),
        "size": path.stat().st_size if path.exists() else 0,
        "mtime": path.stat().st_mtime if path.exists() else 0.0,
        "duration": duration,
        "width": 720,
        "height": 1280,
        "fps": 30.0,
        "has_audio": True,
        "has_video": True,
    }
    values.update(overrides)
    return engine.SourceSpec.from_mapping(values)


class PostClipFoundationTests(unittest.TestCase):
    def test_new_plan_is_conservative_and_unbounded_by_short_duration(self):
        source = _source(duration=3_600.0)
        plan = engine.new_plan(source, name="foundation-plan")
        self.assertEqual(plan.id, "foundation-plan")
        self.assertEqual(plan.output.name, "foundation-plan")
        self.assertTrue(plan.output.preserve_duration)
        self.assertFalse(plan.output.trim)
        self.assertEqual(len(plan.timeline), 1)
        segment = plan.timeline[0]
        self.assertEqual((segment.start, segment.end), (0.0, 3_600.0))
        self.assertEqual((segment.source_start, segment.source_end), (0.0, 3_600.0))
        self.assertFalse(plan.decisions.color_grade.enabled)
        self.assertFalse(plan.decisions.camera.enabled)
        self.assertFalse(plan.decisions.motion_blur.enabled)
        self.assertFalse(plan.decisions.finishing.enabled)
        self.assertFalse(plan.decisions.audio_sync.enabled)
        self.assertEqual(plan.decisions.transitions, ())
        self.assertEqual(plan.decisions.effects, ())
        self.assertEqual(plan.decisions.speed, ())
        self.assertEqual(engine.validate_plan(plan), ())

    def test_plan_json_roundtrip_preserves_structure_and_digest(self):
        source = _source()
        plan = engine.new_plan(source, name="roundtrip")
        document = plan.to_dict()
        restored = engine.EditPlan.from_json(plan.to_json())
        self.assertEqual(restored.to_dict(), document)
        self.assertEqual(engine.plan_digest(restored), engine.plan_digest(plan))

    def test_plan_accepts_only_plain_json_metadata(self):
        source = _source()
        plan = engine.new_plan(source, name="metadata")
        safe = replace(plan, metadata={"note": "__import__('os').system('true')", "beats": [1, 2.5, None]})
        self.assertEqual(engine.validate_plan(safe), ())
        restored = engine.EditPlan.from_json(safe.to_json())
        self.assertEqual(restored.metadata["note"], "__import__('os').system('true')")
        with self.assertRaises(engine.PlanError):
            engine.EditPlan.from_mapping({**plan.to_dict(), "metadata": object()})

    def test_unknown_fields_and_versions_are_rejected(self):
        source = _source()
        document = engine.new_plan(source, name="reject").to_dict()
        with self.assertRaises(engine.PlanError):
            engine.EditPlan.from_mapping({**document, "unexpected": 1})
        with self.assertRaises(engine.PlanError):
            engine.EditPlan.from_mapping({**document, "plan_version": 2})

    def test_invalid_timestamps_are_rejected_during_parsing(self):
        for start, end in ((2.0, 1.0), (-0.1, 1.0), (float("nan"), 1.0), (0.0, float("inf"))):
            with self.subTest(start=start, end=end):
                with self.assertRaises(engine.PlanError):
                    engine.TimelineSegment.from_mapping({
                        "id": "bad", "start": start, "end": end,
                        "source_start": 0.0, "source_end": 1.0,
                    }, 0)

    def test_timeline_overlap_and_duration_mismatch_are_reported(self):
        source = _source(duration=4.0)
        plan = engine.new_plan(source, name="bad-timeline")
        overlapping = replace(plan, timeline=(
            engine.TimelineSegment("a", 0.0, 2.5, 0.0, 2.5),
            engine.TimelineSegment("b", 2.0, 4.0, 2.0, 4.0),
        ))
        issues = engine.validate_plan(overlapping)
        self.assertTrue(any("overlaps" in item for item in issues), issues)

        shifted = replace(plan, timeline=(
            engine.TimelineSegment("a", 0.0, 2.0, 0.5, 2.5),
            engine.TimelineSegment("b", 2.0, 4.0, 2.5, 3.5),
        ))
        issues = engine.validate_plan(shifted)
        self.assertTrue(any("silently changes" in item for item in issues), issues)

    def test_duration_change_requires_explicit_trim_authorization(self):
        source = _source(duration=4.0)
        plan = engine.new_plan(source, name="duration")
        shortened = replace(plan, timeline=(engine.TimelineSegment("a", 0.0, 2.0, 0.0, 2.0),),
                            output=replace(plan.output, preserve_duration=False, timeline_duration=2.0))
        issues = engine.validate_plan(shortened)
        self.assertTrue(any("output.trim=true" in item for item in issues), issues)
        authorized = replace(shortened, output=replace(shortened.output, trim=True))
        self.assertEqual(engine.validate_plan(authorized), ())

    def test_effects_outside_timeline_are_rejected(self):
        source = _source(duration=4.0)
        plan = engine.new_plan(source, name="effects")
        outside = replace(plan, decisions=replace(
            plan.decisions,
            effects=(engine.EventEffect("impact", 5.0, 6.0, kind="impact"),),
        ))
        issues = engine.validate_plan(outside)
        self.assertTrue(any("effect impact is outside" in item for item in issues), issues)

    def test_speed_change_requires_future_authorization(self):
        source = _source(duration=4.0)
        plan = engine.new_plan(source, name="speed")
        changed = replace(plan, decisions=replace(
            plan.decisions,
            speed=(engine.SpeedRamp("ramp", 1.0, 2.0, factor=1.5),),
        ))
        issues = engine.validate_plan(changed)
        self.assertTrue(any("future authorized phase" in item for item in issues), issues)

    def test_missing_source_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT) as folder:
            missing = Path(folder) / "missing.mp4"
            with self.assertRaises(engine.SourceError):
                engine.describe_source(missing)
            descriptor = _source(folder)
            missing_descriptor = replace(descriptor, path=str(missing.resolve()), size=0, mtime=0.0)
            with self.assertRaises(engine.SourceError):
                missing_descriptor.verify()

    def test_output_root_is_isolated_and_on_b(self):
        root = engine.output_root()
        self.assertEqual(root.drive.upper(), "B:")
        self.assertEqual(root.name, "postclip")

    def test_output_path_cannot_escape_engine_root(self):
        source = _source()
        with self.assertRaises(engine.OutputSafetyError):
            engine.resolve_output_path(source.path, "../escape.mp4")

    def test_output_cannot_overwrite_or_contain_source(self):
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT) as folder:
            data = Path(folder) / "data"
            source = _source(folder)
            source_path = Path(source.path)
            with self.assertRaises(engine.OutputSafetyError):
                engine.resolve_output_path(source.path, source.path, data_root=data)
            same_dir = engine.output_root(data) / "postclip-source.mp4"
            same_dir.parent.mkdir(parents=True, exist_ok=True)
            same_dir.write_bytes(b"fake")
            with self.assertRaises(engine.OutputSafetyError):
                engine.resolve_output_path(str(same_dir), "another.mp4", data_root=data)

    def test_prepare_render_does_not_render_or_write_media(self):
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT) as folder:
            source = _source(folder)
            before = Path(source.path).read_bytes()
            plan = engine.new_plan(source, name="intent")
            intent = engine.prepare_render(plan, data_root=Path(folder) / "data")
            self.assertTrue(intent.requires_renderer)
            self.assertFalse(intent.effects_enabled)
            self.assertEqual(intent.plan_digest, engine.plan_digest(plan))
            self.assertEqual(Path(intent.output_path).suffix, ".mp4")
            self.assertFalse(Path(intent.output_path).exists())
            self.assertEqual(Path(source.path).read_bytes(), before)
            self.assertEqual(Path(intent.source_path).resolve(), Path(source.path).resolve())

    def test_failed_prepare_render_writes_nothing(self):
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT) as folder:
            source = _source(folder)
            before = Path(source.path).read_bytes()
            plan = engine.new_plan(source, name="failure")
            broken = replace(plan, output=replace(plan.output, preserve_duration=False, trim=False))
            with self.assertRaises(engine.PlanError):
                engine.prepare_render(broken, data_root=Path(folder) / "data")
            self.assertEqual(Path(source.path).read_bytes(), before)
            self.assertFalse((Path(folder) / "data" / "postclip").exists())

    def test_plan_save_and_load_are_scoped_to_engine_root(self):
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT) as folder:
            data = Path(folder) / "data"
            source = _source(folder)
            plan = engine.new_plan(source, name="saved")
            saved = engine.save_plan(plan, data_root=data)
            self.assertEqual(saved.parent.name, "plans")
            self.assertEqual(engine.load_plan(saved, data_root=data).to_dict(), plan.to_dict())
            outside = Path(folder) / "outside.json"
            outside.write_text(plan.to_json(), encoding="utf-8")
            with self.assertRaises(engine.OutputSafetyError):
                engine.load_plan(outside, data_root=data)

    def test_phase1_has_no_render_effect_or_route_entry_points(self):
        for name in ("attach", "router", "render", "render_video", "apply_effects", "build_filter"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(engine, name))

    def test_module_import_does_not_register_routes(self):
        app = FastAPI()
        before = {route.path for route in app.routes}
        reloaded = importlib.reload(engine)
        after = {route.path for route in app.routes}
        self.assertEqual(before, after)
        self.assertEqual(reloaded.ENGINE_VERSION, "0.1.0")


if __name__ == "__main__":
    unittest.main()
