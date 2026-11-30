import unittest

import timeline
import timeline_coverage as cov


class CoverageAccounting(unittest.TestCase):
    def make_tracker(self, duration=1200, chunk_size=600, overlap=10):
        plan = timeline.plan_timeline(duration, chunk_size, overlap)
        return cov.CoverageTracker(plan)

    def test_planned_coverage_begins_at_zero_ends_at_duration(self):
        tracker = self.make_tracker()
        merged = cov.merge_intervals(tracker.planned_intervals())
        self.assertEqual((merged[0].start, merged[-1].end), (0.0, 1200.0))
        self.assertEqual(len(tracker.planned_core_intervals()), 2)
        self.assertEqual(cov.total_seconds(tracker.planned_core_intervals()), 1200.0)

    def test_pending_intervals_before_any_work(self):
        tracker = self.make_tracker()
        self.assertEqual(len(tracker.pending_intervals()), 2)
        self.assertEqual(tracker.completion_status()["status"], "incomplete")
        self.assertEqual(tracker.progress()["attempted_chunks"], 0)

    def test_attempted_chunk_is_not_counted_as_covered(self):
        tracker = self.make_tracker()
        tracker.mark_attempted("chunk-000000")
        progress = tracker.progress()
        self.assertEqual(progress["attempted_chunks"], 1)
        self.assertEqual(progress["completed_chunks"], 0)
        self.assertEqual(progress["covered_seconds"], 0.0)
        self.assertEqual(progress["coverage_ratio"], 0.0)
        self.assertEqual(progress["status"], "incomplete")

    def test_full_verified_coverage_is_complete(self):
        tracker = self.make_tracker()
        for chunk in tracker.chunks.values():
            tracker.mark_attempted(chunk.chunk_id)
            tracker.mark_completed(chunk.chunk_id)
        progress = tracker.progress()
        self.assertTrue(progress["complete"])
        self.assertEqual(progress["status"], "complete")
        self.assertEqual(progress["covered_seconds"], 1200.0)
        self.assertEqual(progress["gap_seconds"], 0.0)
        self.assertEqual(progress["gaps"], [])
        self.assertEqual(progress["coverage_ratio"], 1.0)

    def test_gap_detection_for_pending_and_failed_intervals(self):
        tracker = self.make_tracker()
        tracker.mark_completed("chunk-000000")
        tracker.mark_failed("chunk-000001", "decode failed", retryable=True)
        progress = tracker.progress()
        self.assertEqual(progress["status"], "incomplete")
        self.assertEqual(progress["covered_seconds"], 590.0)
        self.assertEqual(progress["gap_seconds"], 610.0)
        self.assertEqual(progress["failed_chunks"], 0)
        self.assertEqual(progress["retryable_chunks"], 1)
        self.assertEqual(len(tracker.retryable_intervals()), 1)
        self.assertEqual([(g.start, g.end) for g in tracker.uncovered_intervals()], [(590.0, 1200.0)])

    def test_hard_failed_and_retryable_are_distinct(self):
        tracker = self.make_tracker(1800, 600, 0)
        tracker.mark_failed("chunk-000000", "permanent", retryable=False)
        tracker.mark_failed("chunk-000001", "temporary", retryable=True)
        self.assertEqual(len(tracker.hard_failed_intervals()), 1)
        self.assertEqual(len(tracker.retryable_intervals()), 1)
        self.assertEqual(len(tracker.failed_intervals()), 2)

    def test_retry_tracking_returns_retryable_to_planned(self):
        tracker = self.make_tracker()
        tracker.mark_failed("chunk-000001", "network", retryable=True)
        retried = tracker.retry_chunk("chunk-000001")
        self.assertEqual(retried.status, cov.ChunkStatus.PLANNED)
        self.assertEqual(retried.retries, 1)
        self.assertEqual(retried.attempts, 1)
        self.assertIsNone(retried.last_error)
        with self.assertRaises(ValueError):
            tracker.retry_chunk("chunk-000001")
        self.assertEqual(tracker.retry_all(), [])

    def test_retry_all_includes_unverified_and_canceled_but_not_hard_failed(self):
        tracker = self.make_tracker(1800, 600, 0)
        tracker.mark_completed("chunk-000000", verified=False, error="no hash")
        tracker.cancel_chunk("chunk-000001", "user stopped")
        tracker.mark_failed("chunk-000002", "permanent", retryable=False)
        self.assertEqual(set(tracker.retry_all()), {"chunk-000000", "chunk-000001"})
        self.assertEqual(tracker.chunks["chunk-000002"].status, cov.ChunkStatus.FAILED)

    def test_unverified_completion_is_not_counted(self):
        tracker = self.make_tracker()
        tracker.mark_attempted("chunk-000000")
        tracker.mark_completed("chunk-000000", verified=False, error="missing artifact hash")
        state = tracker.chunks["chunk-000000"]
        self.assertEqual(state.status, cov.ChunkStatus.UNVERIFIED)
        self.assertIsNone(state.success_interval)
        self.assertEqual(tracker.progress()["covered_seconds"], 0.0)
        self.assertEqual(len(tracker.unverified_intervals()), 1)

    def test_canceled_interval_is_uncovered_and_retryable_explicitly(self):
        tracker = self.make_tracker()
        tracker.cancel_chunk("chunk-000000", "operator cancel")
        self.assertEqual(len(tracker.canceled_intervals()), 1)
        self.assertEqual(tracker.progress()["gap_seconds"], 1200.0)
        self.assertIn("chunk-000000", tracker.recovery_work())

    def test_recovery_work_excludes_completed_chunks(self):
        tracker = self.make_tracker(1800, 600, 0)
        tracker.mark_completed("chunk-000000")
        tracker.mark_failed("chunk-000001", "temporary", retryable=True)
        tracker.mark_completed("chunk-000002", verified=False)
        self.assertNotIn("chunk-000000", tracker.recovery_work())
        self.assertEqual(set(tracker.recovery_work()), {"chunk-000001", "chunk-000002"})

    def test_overlapping_success_is_detected_but_counted_once(self):
        tracker = self.make_tracker()
        for chunk in tracker.plan.chunks:
            tracker.mark_completed(chunk.chunk_id, interval=cov.Interval(chunk.start, chunk.end))
        progress = tracker.progress()
        self.assertEqual(progress["covered_seconds"], 1200.0)
        self.assertEqual(progress["coverage_ratio"], 1.0)
        self.assertEqual(len(tracker.overlapping_intervals()), 1)
        self.assertEqual(len(tracker.overlapping_success_intervals()), 1)

    def test_planned_overlap_does_not_appear_in_core_intervals(self):
        tracker = self.make_tracker()
        cores = tracker.planned_core_intervals()
        overlaps = cov.interval_intersections(cores[:-1], cores[1:])
        self.assertEqual(overlaps, [])

    def test_interval_subtraction_handles_touching_and_nested_ranges(self):
        base = [cov.Interval(0.0, 100.0)]
        cuts = [cov.Interval(10.0, 20.0), cov.Interval(20.0, 30.0), cov.Interval(60.0, 65.0)]
        gaps = cov.subtract_intervals(base, cuts)
        self.assertEqual(
            [(item.start, item.end) for item in gaps],
            [(0.0, 10.0), (30.0, 60.0), (65.0, 100.0)],
        )

    def test_invalid_intervals_are_rejected(self):
        for start, end in ((1, 1), (2, 1), (float("nan"), 1), (0, float("inf")), ("0", 1)):
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                cov.Interval(start, end)

    def test_verified_interval_must_be_inside_chunk(self):
        tracker = self.make_tracker()
        with self.assertRaisesRegex(ValueError, "inside the chunk"):
            tracker.mark_completed("chunk-000000", interval=cov.Interval(500.0, 700.0))

    def test_tracker_round_trip_preserves_status_and_counters(self):
        tracker = self.make_tracker()
        tracker.mark_attempted("chunk-000000")
        tracker.mark_completed("chunk-000000")
        tracker.mark_failed("chunk-000001", "temporary", retryable=True)
        restored = cov.CoverageTracker.from_dict(tracker.to_dict())
        self.assertEqual(restored.progress(), tracker.progress())
        self.assertEqual(restored.chunks["chunk-000000"].attempts, 1)
        self.assertEqual(restored.chunks["chunk-000001"].status, cov.ChunkStatus.RETRYABLE)

    def test_restoring_completed_state_without_verified_interval_is_rejected(self):
        tracker = self.make_tracker()
        data = tracker.to_dict()
        data["chunks"]["chunk-000000"]["status"] = "completed"
        data["chunks"]["chunk-000000"]["success_interval"] = None
        with self.assertRaises(ValueError):
            cov.CoverageTracker.from_dict(data)


if __name__ == "__main__":
    unittest.main()
