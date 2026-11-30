import json
import tempfile
import unittest
from pathlib import Path

import timeline
import timeline_checkpoint as ckpt
from timeline_coverage import ChunkStatus


class TimelineCheckpointRecovery(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self.source = {"path": "sample.mp4", "size": 12345, "mtime": 99.5}
        self.settings = {"language": "en", "model_tag": "stage2-foundation"}
        self.path = ckpt.default_checkpoint_path(self.data_dir, "analysis123")

    def tearDown(self):
        self.temp.cleanup()

    def make_session(self, duration=1200, chunk_size=600, overlap=10, source=None, settings=None):
        return ckpt.TimelineSession.create(
            source or self.source,
            duration,
            chunk_size,
            overlap,
            settings if settings is not None else self.settings,
        )

    def test_checkpoint_path_is_outside_root_clip_namespace(self):
        self.assertEqual(self.path.parent.name, "timeline")
        self.assertEqual(self.path.name, "analysis123.json")
        self.assertNotEqual(self.path.parent, self.data_dir)

    def test_save_and_load_round_trip(self):
        session = self.make_session()
        returned = ckpt.save_checkpoint(self.path, session)
        self.assertEqual(returned, self.path)
        result = ckpt.load_checkpoint(self.path)
        self.assertEqual(result.warnings, [])
        self.assertEqual(result.session.to_dict(), session.to_dict())

    def test_resume_reuses_verified_completed_chunk_only(self):
        session = self.make_session()
        session.coverage.mark_attempted("chunk-000000")
        session.coverage.mark_completed("chunk-000000")
        ckpt.save_checkpoint(self.path, session)
        result = ckpt.resume_session(
            self.path,
            self.source,
            1200,
            600,
            10,
            self.settings,
            ckpt.ENGINE_VERSION,
        )
        restored = result.session
        self.assertEqual(restored.coverage.chunks["chunk-000000"].attempts, 1)
        self.assertEqual(restored.coverage.chunks["chunk-000000"].status, ChunkStatus.COMPLETED)
        self.assertEqual(restored.recovery_work(), ["chunk-000001"])
        self.assertEqual(restored.progress()["covered_seconds"], 590.0)
        self.assertNotIn("chunk-000000", restored.recovery_work())

    def test_resume_and_finish_after_retry(self):
        session = self.make_session()
        session.coverage.mark_completed("chunk-000000")
        session.coverage.mark_failed("chunk-000001", "temporary failure", retryable=True)
        ckpt.save_checkpoint(self.path, session)

        resumed = ckpt.resume_session(
            self.path, self.source, 1200, 600, 10, self.settings, ckpt.ENGINE_VERSION
        ).session
        self.assertEqual(resumed.recovery_work(), ["chunk-000001"])
        resumed.retry_all()
        resumed.coverage.mark_completed("chunk-000001")
        ckpt.save_checkpoint(self.path, resumed, allow_replace=True)

        final = ckpt.load_checkpoint(self.path).session
        self.assertTrue(final.progress()["complete"])
        self.assertEqual(final.coverage.chunks["chunk-000000"].attempts, 1)
        self.assertEqual(final.coverage.chunks["chunk-000001"].retries, 1)

    def test_source_identity_mismatch_is_rejected(self):
        session = self.make_session()
        ckpt.save_checkpoint(self.path, session)
        with self.assertRaises(ckpt.SourceMismatch):
            ckpt.resume_session(
                self.path,
                {"path": "other.mp4", "size": 12345, "mtime": 99.5},
                1200,
                600,
                10,
                self.settings,
                ckpt.ENGINE_VERSION,
            )

    def test_settings_plan_and_engine_mismatches_are_rejected(self):
        session = self.make_session()
        ckpt.save_checkpoint(self.path, session)
        with self.assertRaises(ckpt.ParameterMismatch):
            ckpt.resume_session(self.path, self.source, 1200, 600, 10, {"language": "fr"}, ckpt.ENGINE_VERSION)
        with self.assertRaises(ckpt.ParameterMismatch):
            ckpt.resume_session(self.path, self.source, 1200, 300, 10, self.settings, ckpt.ENGINE_VERSION)
        with self.assertRaises(ckpt.ParameterMismatch):
            ckpt.resume_session(self.path, self.source, 1200, 600, 10, self.settings, "other-engine")

    def test_invalid_checkpoint_json_is_reported(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointCorrupt):
            ckpt.load_checkpoint(self.path)

    def test_truncated_checkpoint_is_reported(self):
        session = self.make_session()
        ckpt.save_checkpoint(self.path, session)
        text = self.path.read_text(encoding="utf-8")
        self.path.write_text(text[: len(text) // 2], encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointCorrupt):
            ckpt.load_checkpoint(self.path)

    def test_payload_tampering_is_detected(self):
        session = self.make_session()
        ckpt.save_checkpoint(self.path, session)
        document = json.loads(self.path.read_text(encoding="utf-8"))
        document["payload"]["coverage"]["chunks"]["chunk-000000"]["status"] = "completed"
        self.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointCorrupt):
            ckpt.load_checkpoint(self.path)

    def test_unsupported_schema_is_rejected(self):
        session = self.make_session()
        ckpt.save_checkpoint(self.path, session)
        document = json.loads(self.path.read_text(encoding="utf-8"))
        document["schema_version"] = 999
        self.path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointCorrupt):
            ckpt.load_checkpoint(self.path)

    def test_stale_temporary_file_is_reported_without_invalidating_checkpoint(self):
        session = self.make_session()
        ckpt.save_checkpoint(self.path, session)
        stale = self.path.parent / f".{self.path.name}.tmp.deadbeef"
        stale.write_text("partial", encoding="utf-8")
        result = ckpt.load_checkpoint(self.path)
        self.assertEqual(result.session.source_hash, session.source_hash)
        self.assertTrue(any("temporary file" in item for item in result.warnings))

    def test_save_refuses_to_overwrite_existing_checkpoint(self):
        ckpt.save_checkpoint(self.path, self.make_session())
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.save_checkpoint(self.path, self.make_session(duration=1800))

    def test_save_refuses_to_overwrite_unrelated_source(self):
        ckpt.save_checkpoint(self.path, self.make_session())
        with self.assertRaises(ckpt.SourceMismatch):
            ckpt.save_checkpoint(
                self.path,
                self.make_session(source={"path": "other.mp4", "size": 1}),
                allow_replace=True,
            )

    def test_save_refuses_to_overwrite_corrupt_checkpoint_unless_explicit(self):
        ckpt.save_checkpoint(self.path, self.make_session())
        self.path.write_text("broken", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.save_checkpoint(self.path, self.make_session(), allow_replace=True)
        ckpt.save_checkpoint(self.path, self.make_session(), allow_replace=True, replace_corrupt=True)
        self.assertEqual(ckpt.load_checkpoint(self.path).session.source_hash, self.make_session().source_hash)

    def test_resume_or_create_fresh_and_corrupt_behavior(self):
        fresh = ckpt.resume_or_create(self.path, self.source, 1200, 600, 10, self.settings)
        self.assertTrue(any("created fresh" in item for item in fresh.warnings))
        self.assertEqual(fresh.session.recovery_work(), ["chunk-000000", "chunk-000001"])
        ckpt.save_checkpoint(self.path, fresh.session)
        self.path.write_text("broken", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointCorrupt):
            ckpt.resume_or_create(self.path, self.source, 1200, 600, 10, self.settings)

    def test_checkpoint_missing_is_explicit(self):
        with self.assertRaises(ckpt.CheckpointMissing):
            ckpt.resume_session(self.path, self.source, 1200, 600, 10, self.settings)

    def test_source_identity_with_non_json_value_is_rejected(self):
        with self.assertRaises(ckpt.CheckpointError):
            ckpt.TimelineSession.create({"path": Path("sample.mp4")}, 1200, 600, 10)

    def test_checkpoint_contains_no_partial_temporary_file_after_save(self):
        ckpt.save_checkpoint(self.path, self.make_session())
        temps = list(self.path.parent.glob(f".{self.path.name}.tmp.*"))
        self.assertEqual(temps, [])

    def test_checkpoint_round_trip_keeps_plan_identity(self):
        session = self.make_session(905.25, 300, 7.5)
        ckpt.save_checkpoint(self.path, session)
        result = ckpt.load_checkpoint(
            self.path,
            expected_plan=timeline.plan_timeline(905.25, 300, 7.5),
        )
        self.assertEqual(result.session.plan.plan_id, session.plan.plan_id)


if __name__ == "__main__":
    unittest.main()
