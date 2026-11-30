import math
import unittest

import timeline


class TimelinePlanning(unittest.TestCase):
    def test_very_short_source_single_chunk(self):
        plan = timeline.plan_timeline(0.25, 600, 5)
        self.assertEqual(len(plan.chunks), 1)
        chunk = plan.chunks[0]
        self.assertEqual((chunk.start, chunk.end), (0.0, 0.25))
        self.assertEqual((chunk.core_start, chunk.core_end), (0.0, 0.25))

    def test_source_shorter_than_chunk_is_not_cut_off(self):
        plan = timeline.plan_timeline(30, 600, 5)
        self.assertEqual(len(plan.chunks), 1)
        self.assertEqual(plan.chunks[0].end, 30.0)
        self.assertEqual(timeline.planned_core_seconds(plan), 30.0)

    def test_exact_chunk_boundary_zero_overlap(self):
        plan = timeline.plan_timeline(1200, 600, 0)
        self.assertEqual(len(plan.chunks), 2)
        self.assertEqual([c.interval for c in plan.chunks], [(0.0, 600.0), (600.0, 1200.0)])
        self.assertEqual([c.core_interval for c in plan.chunks], [(0.0, 600.0), (600.0, 1200.0)])

    def test_exact_chunk_boundary_with_overlap_has_no_gap_or_duplicate_core(self):
        plan = timeline.plan_timeline(1200, 600, 10)
        self.assertEqual([c.interval for c in plan.chunks], [(0.0, 600.0), (590.0, 1200.0)])
        self.assertEqual([c.core_interval for c in plan.chunks], [(0.0, 590.0), (590.0, 1200.0)])
        self.assertEqual(plan.chunks[0].overlap_after, 10.0)
        self.assertEqual(plan.chunks[1].overlap_before, 0.0)
        self.assertEqual(timeline.planned_core_seconds(plan), 1200.0)
        timeline.validate_plan(plan)

    def test_fractional_duration_chunk_and_overlap(self):
        plan = timeline.plan_timeline(10.5, 4, 1)
        self.assertEqual(
            [c.interval for c in plan.chunks],
            [(0.0, 4.0), (3.0, 7.0), (6.0, 10.5)],
        )
        self.assertEqual(
            [c.core_interval for c in plan.chunks],
            [(0.0, 3.0), (3.0, 6.0), (6.0, 10.5)],
        )
        self.assertEqual(timeline.planned_core_seconds(plan), 10.5)
        timeline.validate_plan(plan)

    def test_final_partial_chunk_is_retained(self):
        plan = timeline.plan_timeline(1250, 600, 10)
        self.assertEqual(len(plan.chunks), 3)
        self.assertEqual(plan.chunks[-1].end, 1250.0)
        self.assertEqual(plan.chunks[-1].core_end, 1250.0)
        self.assertEqual(plan.chunks[-1].overlap_after, 0.0)
        timeline.validate_plan(plan)

    def test_long_duration_planning_is_bounded_without_decoding(self):
        duration = 100 * 3600
        plan = timeline.plan_timeline(duration)
        self.assertGreater(len(plan.chunks), 500)
        self.assertLess(len(plan.chunks), 1000)
        self.assertEqual(plan.chunks[0].start, 0.0)
        self.assertEqual(plan.chunks[-1].end, float(duration))
        self.assertEqual(timeline.planned_core_seconds(plan), float(duration))
        timeline.validate_plan(plan)

    def test_caller_supplied_max_chunks_guard_is_optional(self):
        with self.assertRaisesRegex(ValueError, "max_chunks"):
            timeline.plan_timeline(3600, 1, 0, max_chunks=10)
        plan = timeline.plan_timeline(3600, 600, 0)
        self.assertEqual(len(plan.chunks), 6)

    def test_zero_overlap_behavior(self):
        plan = timeline.plan_timeline(1800, 600, 0)
        for chunk in plan.chunks:
            self.assertEqual(chunk.overlap_before, 0.0)
            self.assertEqual(chunk.overlap_after, 0.0)
        self.assertEqual(timeline.planned_core_seconds(plan), 1800.0)

    def test_invalid_parameters_are_rejected(self):
        invalid = [
            (0, 600, 0),
            (-1, 600, 0),
            (float("nan"), 600, 0),
            (float("inf"), 600, 0),
            (100, 0, 0),
            (100, -1, 0),
            (100, float("inf"), 0),
            (100, 600, -1),
            (100, 600, 600),
            (100, 600, 601),
            (100, True, 0),
            (100, 600, "5"),
            ("100", 600, 0),
        ]
        for duration, chunk_size, overlap in invalid:
            with self.subTest(duration=duration, chunk_size=chunk_size, overlap=overlap), self.assertRaises(ValueError):
                timeline.plan_timeline(duration, chunk_size, overlap)

    def test_invalid_max_chunks_is_rejected(self):
        for value in (0, -1, True, 1.5, "10"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                timeline.plan_timeline(100, 10, 0, max_chunks=value)

    def test_planning_is_deterministic_with_unique_ids(self):
        first = timeline.plan_timeline(1234.567, 300, 7.5)
        second = timeline.plan_timeline(1234.567, 300, 7.5)
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(first.plan_id, second.plan_id)
        ids = timeline.chunk_ids(first)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids, tuple(sorted(ids)))

    def test_plan_round_trip_and_validation(self):
        plan = timeline.plan_timeline(905.25, 300, 7.5)
        rebuilt = timeline.TimelinePlan.from_dict(plan.to_dict())
        self.assertEqual(rebuilt, plan)
        timeline.validate_plan(rebuilt)

    def test_corrupted_plan_is_rejected(self):
        plan = timeline.plan_timeline(905.25, 300, 7.5)
        data = plan.to_dict()
        data["chunks"][1]["end"] = data["chunks"][1]["end"] + 1
        with self.assertRaises(ValueError):
            timeline.TimelinePlan.from_dict(data)

    def test_plan_contains_no_nan_or_infinite_boundaries(self):
        plan = timeline.plan_timeline(17.5, 4, 0.5)
        for chunk in plan.chunks:
            for value in (chunk.start, chunk.end, chunk.core_start, chunk.core_end):
                self.assertTrue(math.isfinite(value))


if __name__ == "__main__":
    unittest.main()
