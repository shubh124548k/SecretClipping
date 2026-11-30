"""Focused correctness and performance tests for Stage 8 optimizations."""

import os
import random
import sys
import tempfile
import time
import tracemalloc
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(__file__))

from test_clip_metadata import (
    SOURCE,
    make_candidate,
    make_event,
    make_record,
    refine,
    refs_from,
    transcript,
    word,
)

import clip_metadata as meta
import timeline
import timeline_checkpoint as tc
import timeline_coverage as cov


class IntervalOptimizationTests(unittest.TestCase):
    def test_interval_intersections_match_brute_force_reference(self):
        rng = random.Random(8)
        for _ in range(120):
            left = []
            right = []
            for _ in range(rng.randint(0, 8)):
                start = rng.randrange(0, 80) / 2
                end = start + rng.randrange(1, 20) / 2
                left.append(cov.Interval(start, end))
            for _ in range(rng.randint(0, 8)):
                start = rng.randrange(0, 80) / 2
                end = start + rng.randrange(1, 20) / 2
                right.append(cov.Interval(start, end))
            expected = []
            for first in left:
                first_start, first_end = first.decimals
                for second in right:
                    second_start, second_end = second.decimals
                    start = max(first_start, second_start)
                    end = min(first_end, second_end)
                    if end > start:
                        expected.append(cov.Interval(float(start), float(end)))
            expected = cov.merge_intervals(expected)
            actual = cov.interval_intersections(left, right)
            self.assertEqual(
                [(item.start, item.end) for item in actual],
                [(item.start, item.end) for item in expected],
            )

    def test_large_timeline_progress_is_bounded_and_preserves_full_coverage(self):
        plan = timeline.plan_timeline(21600.0, 10.0, 1.0)
        tracker = cov.CoverageTracker.from_plan(plan)
        self.assertEqual(len(plan.chunks), 2400)
        for chunk in plan.chunks:
            tracker.mark_completed(
                chunk.chunk_id,
                verified=True,
                interval=cov.Interval(chunk.core_start, chunk.core_end),
            )
        started = time.perf_counter()
        progress = tracker.progress()
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0, f"large progress took {elapsed:.3f}s")
        self.assertEqual(progress["status"], "complete")
        self.assertTrue(progress["complete"])
        self.assertEqual(progress["covered_seconds"], 21600.0)
        self.assertEqual(progress["gap_seconds"], 0.0)
        self.assertEqual(progress["completed_chunks"], 2400)
        self.assertGreaterEqual(progress["overlap_regions"], 1)

    def test_failed_and_uncovered_intervals_remain_visible(self):
        plan = timeline.plan_timeline(30.0, 10.0, 1.0)
        tracker = cov.CoverageTracker.from_plan(plan)
        chunks = plan.chunks
        tracker.mark_completed(
            chunks[0].chunk_id,
            verified=True,
            interval=cov.Interval(chunks[0].core_start, chunks[0].core_end),
        )
        tracker.mark_failed(chunks[1].chunk_id, "resource failure", retryable=False)
        progress = tracker.progress()
        self.assertEqual(progress["status"], "incomplete")
        self.assertGreater(progress["gap_seconds"], 0.0)
        self.assertEqual(progress["failed_chunks"], 1)
        failed_interval = cov.Interval(chunks[1].core_start, chunks[1].core_end)
        self.assertIn(failed_interval, tracker.hard_failed_intervals())
        self.assertIn(chunks[2].chunk_id, tracker.recovery_work())


class MetadataIndexTests(unittest.TestCase):
    def make_fixture(self, start=10.0, end=12.0):
        record = make_record(
            "r-audio",
            "audio",
            start=0.0,
            end=60.0,
            events=[{"type": "peak", "start": start + 0.2, "end": end - 0.2, "rms": 0.2}],
        )
        refs = refs_from(record)
        event = make_event(start, end, records=refs, signals=("audio_peak",))
        candidate = make_candidate(start, end, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[record])
        return record, event, refined

    def test_clip_words_index_matches_full_scan(self):
        _, _, refined = self.make_fixture()
        words = [
            word(8.0, 9.0, "before"),
            word(9.5, 10.5, "crossing-left"),
            word(10.1, 10.9, "inside-one"),
            word(10.9, 11.6, "inside-two"),
            word(11.8, 12.2, "crossing-right"),
            word(13.0, 14.0, "after"),
        ]
        item = transcript(*words)
        transcripts = meta._coerce_transcripts([item], [])
        index = meta._MetadataIndex.build([], [], transcripts)
        transcript_record = transcripts[0]
        full_diagnostics = []
        indexed_diagnostics = []
        full = meta._clip_words(refined, transcript_record, full_diagnostics, "c")
        indexed = meta._clip_words(
            refined,
            transcript_record,
            indexed_diagnostics,
            "c",
            index.word_indexes[id(transcript_record)],
        )
        self.assertEqual(full, indexed)
        self.assertEqual(full_diagnostics, indexed_diagnostics)
        self.assertEqual([item["text"] for item in indexed], ["inside-one", "inside-two"])

    def test_record_indices_match_brute_force_overlap(self):
        records = []
        for index in range(8):
            start = index * 2.0
            records.append(
                SimpleNamespace(
                    record_id=f"r-{index}",
                    source_identity=dict(SOURCE),
                    status="ok",
                    start=start,
                    end=start + 1.0,
                )
            )
        index = meta._MetadataIndex.build([], records, [])
        source_hash = meta._source_hash(SOURCE)
        entry = index.records_by_source[source_hash]
        refined = SimpleNamespace(start=5.0, end=8.0, source_identity=dict(SOURCE))
        expected = [
            position
            for position, record in enumerate(records)
            if record.start < refined.end - meta.TIME_TOLERANCE
            and record.end > refined.start + meta.TIME_TOLERANCE
        ]
        self.assertEqual(meta._record_indices(entry, refined), expected)

    def test_index_is_built_per_call_and_reflects_changed_inputs(self):
        record, event, refined = self.make_fixture()
        first = meta.generate_metadata(refined, evidence_records=[record], events=[event])
        self.assertIn("audio-evidence", first.candidates[0].tags)
        failed = make_record("r-audio", "visual", status="failed", start=0.0, end=60.0)
        second = meta.generate_metadata(refined, evidence_records=[failed], events=[event])
        self.assertNotIn("audio-evidence", second.candidates[0].tags)
        self.assertNotIn("visual-evidence", second.candidates[0].tags)
        self.assertNotEqual(
            first.candidates[0].compute_id(),
            second.candidates[0].compute_id(),
        )

    def test_determinism_under_input_reordering(self):
        _, event, refined = self.make_fixture()
        records = [
            make_record("r-audio", "audio", start=0.0, end=60.0),
            make_record("r-other", "visual", start=0.0, end=60.0),
        ]
        events = [event]
        first = meta.generate_metadata(refined, evidence_records=records, events=events)
        second = meta.generate_metadata(refined, evidence_records=list(reversed(records)), events=events)
        self.assertEqual(
            first.candidates[0].to_dict(),
            second.candidates[0].to_dict(),
        )

    def test_cancellation_after_index_build_remains_explicit(self):
        _, event, refined = self.make_fixture()
        refinements = [refined for _ in range(8)]
        calls = 0

        def cancel():
            nonlocal calls
            calls += 1
            return calls > 2

        result = meta.generate_metadata(
            refinements,
            events=[event],
            cancel=cancel,
        )
        self.assertTrue(result.cancelled)
        self.assertLess(len(result.candidates), len(refinements))
        self.assertTrue(any("cancelled" in item for item in result.diagnostics))

    def test_large_candidate_workload_is_bounded(self):
        count = 400
        events = []
        records = []
        refinements = []
        words = []
        for index in range(count):
            start = index * 2.0
            record = make_record(
                f"r-{index}",
                "audio",
                start=start,
                end=start + 1.0,
                events=[{"type": "peak", "start": start + 0.2, "end": start + 0.8, "rms": 0.2}],
            )
            refs = refs_from(record)
            event = make_event(start, start + 1.0, records=refs, prefix=f"e-{index}", signals=("audio_peak",))
            candidate = make_candidate(start, start + 1.0, events=[event], records=refs, tag=f"c-{index}")
            records.append(record)
            events.append(event)
            refinements.append(refine(candidate, events=[event], records=[record]))
            words.append(word(start, start + 1.0, f"word{index}"))

        data = meta._coerce_transcripts([transcript(*words)], [])
        tracemalloc.start()
        started = time.perf_counter()
        result = meta.generate_metadata(
            refinements,
            events=events,
            evidence_records=records,
            transcripts=data,
        )
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(len(result.candidates), count)
        self.assertLess(elapsed, 15.0, f"large metadata workload took {elapsed:.3f}s")
        self.assertLess(peak / (1024 * 1024), 100.0, f"peak was {peak / (1024 * 1024):.2f} MiB")


class RecoveryTests(unittest.TestCase):
    def test_checkpoint_recovery_excludes_verified_work(self):
        plan = timeline.plan_timeline(40.0, 10.0, 1.0)
        session = tc.TimelineSession.create(
            SOURCE,
            40.0,
            10.0,
            1.0,
            settings={"analysis": "stage8"},
        )
        chunks = session.plan.chunks
        session.coverage.mark_completed(
            chunks[0].chunk_id,
            verified=True,
            interval=cov.Interval(chunks[0].core_start, chunks[0].core_end),
        )
        session.coverage.mark_failed(chunks[1].chunk_id, "interrupted")
        with tempfile.TemporaryDirectory(prefix="stage8-test-") as directory:
            path = os.path.join(directory, "session.json")
            tc.save_checkpoint(path, session)
            loaded = tc.load_checkpoint(path)
        self.assertEqual(loaded.session.engine_version, session.engine_version)
        self.assertEqual(len(loaded.session.plan.chunks), len(plan.chunks))
        self.assertNotIn(chunks[0].chunk_id, loaded.session.coverage.recovery_work())
        self.assertIn(chunks[1].chunk_id, loaded.session.coverage.recovery_work())
        self.assertEqual(loaded.session.coverage.completion_status()["status"], "incomplete")


if __name__ == "__main__":
    unittest.main()
