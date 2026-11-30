"""Incremental checkpoint/evidence persistence contracts."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import storage  # noqa: F401  - pins all project paths to B:\SecretClipping
import stage_engine
import timeline_checkpoint as ckpt

TMP_ROOT = Path(r"B:\SecretClipping\runtime\cache\tmp")


class IncrementalPersistence(unittest.TestCase):
    def setUp(self):
        TMP_ROOT.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=str(TMP_ROOT))
        self.data_dir = Path(self.temp.name)
        self.source = {"path": "sample.mp4", "size": 12345, "mtime": 99.5}
        self.settings = {"language": "en"}
        self.path = ckpt.default_checkpoint_path(self.data_dir, "analysis123")

    def tearDown(self):
        self.temp.cleanup()

    def make_session(self):
        session = ckpt.TimelineSession.create(self.source, 120, 60, 5, self.settings)
        ckpt.save_checkpoint(self.path, session)
        return session

    def test_checkpoint_delta_recovers_completed_chunk(self):
        session = self.make_session()
        base_hash = ckpt.load_checkpoint(self.path).payload_hash
        session.coverage.mark_attempted("chunk-000000")
        session.coverage.mark_completed("chunk-000000")
        ckpt.save_checkpoint_delta(self.path, session, "chunk-000000", base_hash)

        restored = ckpt.load_checkpoint(self.path).session
        self.assertEqual(restored.coverage.chunks["chunk-000000"].status.value, "completed")
        self.assertEqual(restored.recovery_work(), ["chunk-000001"])

    def test_corrupt_checkpoint_delta_is_detected(self):
        session = self.make_session()
        base_hash = ckpt.load_checkpoint(self.path).payload_hash
        session.coverage.mark_attempted("chunk-000000")
        session.coverage.mark_completed("chunk-000000")
        ckpt.save_checkpoint_delta(self.path, session, "chunk-000000", base_hash)
        delta = ckpt.checkpoint_delta_path(self.path, "chunk-000000")
        document = json.loads(delta.read_text(encoding="utf-8"))
        document["body"]["state"]["status"] = "planned"
        delta.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointCorrupt):
            ckpt.load_checkpoint(self.path)

    def test_stale_delta_is_ignored_after_normalization_and_can_be_cleared(self):
        session = self.make_session()
        base_hash = ckpt.load_checkpoint(self.path).payload_hash
        session.coverage.mark_attempted("chunk-000000")
        session.coverage.mark_completed("chunk-000000")
        ckpt.save_checkpoint_delta(self.path, session, "chunk-000000", base_hash)
        ckpt.save_checkpoint(self.path, session, allow_replace=True)
        restored = ckpt.load_checkpoint(self.path).session
        self.assertEqual(restored.coverage.chunks["chunk-000000"].status.value, "completed")
        self.assertEqual(ckpt.clear_checkpoint_deltas(self.path), 1)
        self.assertEqual(list(self.path.parent.glob("*.coverage.*.json")), [])

    def test_interrupted_checkpoint_delta_temp_is_reported_without_invalidating(self):
        session = self.make_session()
        base_hash = ckpt.load_checkpoint(self.path).payload_hash
        session.coverage.mark_attempted("chunk-000000")
        session.coverage.mark_completed("chunk-000000")
        ckpt.save_checkpoint_delta(self.path, session, "chunk-000000", base_hash)
        stale = self.path.parent / f".{self.path.stem}.coverage.chunk-000000.tmp.deadbeef"
        stale.write_text("partial", encoding="utf-8")
        result = ckpt.load_checkpoint(self.path)
        self.assertTrue(any("temporary file" in item for item in result.warnings))
        self.assertEqual(result.session.coverage.chunks["chunk-000000"].status.value, "completed")

    def test_evidence_segments_aggregate_without_duplicates(self):
        sidecar = stage_engine.evidence_path(self.path)
        expected = {
            "source_hash": "source",
            "settings_hash": "settings",
            "engine_version": stage_engine.ENGINE_VERSION,
        }
        first = {"record_id": "a", "chunk_id": "chunk-000000", "start": 0.0}
        second = {"record_id": "b", "chunk_id": "chunk-000001", "start": 60.0}
        stage_engine._save_evidence(sidecar, [first], expected)
        stage_engine._save_evidence_segment(sidecar, "chunk-000001", [second], expected)
        stage_engine._save_evidence_segment(sidecar, "chunk-000001", [second], expected)

        records, warnings = stage_engine._load_evidence(sidecar, expected)
        self.assertEqual(warnings, [])
        self.assertEqual([item["record_id"] for item in records], ["a", "b"])
        self.assertEqual(stage_engine._clear_evidence_segments(sidecar), 1)
        records, warnings = stage_engine._load_evidence(sidecar, expected)
        self.assertEqual(warnings, [])
        self.assertEqual([item["record_id"] for item in records], ["a"])

    def test_stale_evidence_temp_is_ignored_and_corrupt_segment_is_detected(self):
        sidecar = stage_engine.evidence_path(self.path)
        expected = {
            "source_hash": "source",
            "settings_hash": "settings",
            "engine_version": stage_engine.ENGINE_VERSION,
        }
        record = {"record_id": "a", "chunk_id": "chunk-000000", "start": 0.0}
        stage_engine._save_evidence_segment(sidecar, "chunk-000000", [record], expected)
        segment = stage_engine.evidence_segment_path(sidecar, "chunk-000000")
        stale = sidecar.parent / f".{segment.name}.tmp.deadbeef"
        stale.write_text("partial", encoding="utf-8")
        records, warnings = stage_engine._load_evidence(sidecar, expected)
        self.assertEqual(warnings, [])
        self.assertEqual([item["record_id"] for item in records], ["a"])

        document = json.loads(segment.read_text(encoding="utf-8"))
        document["body"]["records"][0]["record_id"] = "tampered"
        segment.write_text(json.dumps(document), encoding="utf-8")
        _, warnings = stage_engine._load_evidence(sidecar, expected)
        self.assertTrue(any("hash mismatch" in item for item in warnings))


if __name__ == "__main__":
    unittest.main()
