import json
import tempfile
import unittest
from pathlib import Path

import evidence as ev
import timeline_checkpoint as ckpt
import timeline_coverage as cov
import timeline_evidence


def fake_record(source, chunk, config, status=ev.EvidenceStatus.OK, errors=None):
    return ev.EvidenceRecord.create(
        ev.EvidenceType.AUDIO,
        source,
        chunk,
        {"extractor": "fake", **config},
        status,
        {"value": 1.0},
        [],
        errors or [],
    )


class TimelineEvidenceBridge(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data_dir = Path(self.temp.name)
        self.path = ckpt.default_checkpoint_path(self.data_dir, "stage3test")
        self.session = ckpt.TimelineSession.create(
            {"path": "sample.mp4", "size": 10},
            4.0,
            2.0,
            0.0,
            {},
        )

    def extractors(self, status=ev.EvidenceStatus.OK, errors=None):
        return {"fake": lambda source, chunk, config: fake_record(source, chunk, config, status, errors)}

    def test_processed_chunk_is_completed_only_with_valid_evidence(self):
        result = timeline_evidence.process_chunk(
            self.session,
            "chunk-000000",
            extractors=self.extractors(),
            checkpoint_path=self.path,
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.records), 1)
        json.dumps(result.records[0].to_dict(), allow_nan=False)
        progress = self.session.progress()
        self.assertEqual(progress["covered_seconds"], 2.0)
        self.assertEqual(progress["gap_seconds"], 2.0)
        restored = ckpt.load_checkpoint(self.path).session
        self.assertEqual(restored.recovery_work(), ["chunk-000001"])
        self.assertEqual(restored.coverage.chunks["chunk-000000"].status, cov.ChunkStatus.COMPLETED)

    def test_extractor_exception_is_a_retryable_failure(self):
        def boom(source, chunk, config):
            raise RuntimeError("decode failed")

        result = timeline_evidence.process_chunk(
            self.session,
            "chunk-000000",
            extractors={"fake": boom},
            checkpoint_path=self.path,
        )
        self.assertEqual(result.status, "failed")
        self.assertIn("decode failed", result.errors[0])
        state = self.session.coverage.chunks["chunk-000000"]
        self.assertEqual(state.status, cov.ChunkStatus.RETRYABLE)
        self.assertIn("decode failed", state.last_error)
        restored = ckpt.load_checkpoint(self.path).session
        self.assertEqual(set(restored.recovery_work()), {"chunk-000000", "chunk-000001"})

    def test_failed_evidence_without_message_still_fails_the_chunk(self):
        result = timeline_evidence.process_chunk(
            self.session,
            "chunk-000000",
            extractors=self.extractors(ev.EvidenceStatus.FAILED),
        )
        self.assertEqual(result.status, "failed")
        self.assertTrue(any("reported failure" in item for item in result.errors))
        self.assertEqual(self.session.coverage.chunks["chunk-000000"].status, cov.ChunkStatus.RETRYABLE)

    def test_invalid_extractor_return_is_not_counted_as_success(self):
        result = timeline_evidence.process_chunk(
            self.session,
            "chunk-000000",
            extractors={"fake": lambda source, chunk, config: {"not": "a record"}},
        )
        self.assertEqual(result.status, "failed")
        self.assertTrue(any("EvidenceRecord" in item for item in result.errors))

    def test_run_recovery_skips_completed_work_and_respects_limit(self):
        self.session.coverage.mark_completed("chunk-000000")
        results = timeline_evidence.run_recovery(
            self.session,
            extractors=self.extractors(),
            max_chunks=1,
        )
        self.assertEqual([item.chunk_id for item in results], ["chunk-000001"])
        self.assertTrue(self.session.progress()["complete"])
        self.assertEqual(self.session.progress()["covered_seconds"], 4.0)

    def test_invalid_max_chunks_is_rejected(self):
        for value in (0, -1, True, 1.5, "1"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                timeline_evidence.run_recovery(self.session, extractors=self.extractors(), max_chunks=value)

    def test_checkpoint_failure_rolls_back_in_memory_coverage(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("broken", encoding="utf-8")
        with self.assertRaises(ckpt.CheckpointError):
            timeline_evidence.process_chunk(
                self.session,
                "chunk-000000",
                extractors=self.extractors(),
                checkpoint_path=self.path,
            )
        state = self.session.coverage.chunks["chunk-000000"]
        self.assertEqual(state.status, cov.ChunkStatus.PLANNED)
        self.assertIsNone(state.success_interval)
        self.assertEqual(self.session.progress()["covered_seconds"], 0.0)


if __name__ == "__main__":
    unittest.main()
