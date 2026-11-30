import copy
import json
import time
import unittest
from types import SimpleNamespace

import context_events as ce
import event_continuity as ec
import evidence as ev
import timeline
import timeline_checkpoint as ckpt

SOURCE = {"path": "sample.mp4", "size": 10}


def make_plan(duration=12.0, chunk_size=5.0, overlap=1.0):
    return timeline.plan_timeline(duration, chunk_size, overlap)


def custom_chunk(index, chunk_id, start, end, core_start, core_end):
    return SimpleNamespace(
        index=index,
        chunk_id=chunk_id,
        start=start,
        end=end,
        core_start=core_start,
        core_end=core_end,
    )


def make_record(
    chunk,
    events=None,
    measurements=None,
    *,
    evidence_type="audio",
    status="ok",
    variant="a",
    source=None,
    parameters=None,
):
    params = {"variant": variant}
    params.update(parameters or {})
    return ev.EvidenceRecord.create(
        evidence_type,
        dict(source or SOURCE),
        chunk,
        params,
        status,
        measurements or {},
        copy.deepcopy(events or []),
        [],
    )


def peak(start, end=None, rms=0.2):
    end = start + 0.25 if end is None else end
    return {"type": "peak", "start": start, "end": end, "rms": rms}


def level_change(start, end=None, rms=0.2):
    end = start + 0.25 if end is None else end
    return {"type": "quiet_to_loud", "start": start, "end": end, "from_rms": 0.01, "to_rms": rms}


def scene_change(start, end=None, diff=30.0):
    end = start + 0.5 if end is None else end
    return {"type": "scene_change", "start": start, "end": end, "mean_abs_diff": diff}


def audio_windows(points):
    return {"windows": [{"start": start, "end": start + 0.25, "rms": rms} for start, rms in points]}


def visual_samples(points):
    return {
        "sampled_frames": [
            {"start": start, "end": start + 0.5, "mean_abs_diff": diff} for start, diff in points
        ]
    }


def session_with(plan, completed=(), failed=()):
    session = ckpt.TimelineSession.create(SOURCE, plan.duration, plan.chunk_size, plan.overlap)
    for chunk_id in completed:
        session.coverage.mark_completed(chunk_id)
    for chunk_id in failed:
        session.coverage.mark_failed(chunk_id, "decode failed", retryable=False)
    return session


def contains_forbidden_key(value):
    forbidden = {"score", "rank", "viral", "candidate", "clip_selection", "semantic_label"}
    if isinstance(value, dict):
        if any(str(key).lower() in forbidden for key in value):
            return True
        return any(contains_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_forbidden_key(item) for item in value)
    return False


class ContextEventConstruction(unittest.TestCase):
    def test_single_evidence_point_becomes_one_bounded_event(self):
        plan = make_plan(10.0, 4.0, 0.0)
        record = make_record(plan.chunks[0], [peak(1.0, 1.25)])
        result = ec.build_events([record])
        self.assertEqual(len(result.events), 1)
        event = result.events[0]
        self.assertEqual((event.start, event.end), (1.0, 1.25))
        self.assertEqual(len(event.observations), 1)
        self.assertEqual(event.status, ce.EventStatus.CONSTRUCTED.value)
        self.assertEqual(event.certainty["level"], "single_signal")

    def test_multiple_related_observations_group_into_one_event(self):
        plan = make_plan(10.0, 10.0, 1.0)
        audio = make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="audio")
        visual = make_record(plan.chunks[0], [scene_change(1.3, 1.5)], evidence_type="visual", variant="visual")
        result = ec.build_events([audio, visual])
        self.assertEqual(len(result.events), 1)
        signals = {item["signal"] for item in result.events[0].observations}
        self.assertEqual(signals, {"audio_peak", "visual_scene_change"})
        self.assertEqual(result.events[0].certainty["level"], "multi_signal")
        self.assertEqual(len(result.events[0].evidence_refs), 2)

    def test_audio_visual_timing_offsets_align_on_source_timeline(self):
        plan = make_plan(10.0, 4.0, 1.0)
        audio = make_record(
            plan.chunks[0],
            [level_change(2.75, 3.0)],
            variant="audio-offset",
        )
        visual = make_record(
            plan.chunks[1],
            [scene_change(3.0, 3.5)],
            evidence_type="visual",
            variant="visual-offset",
        )
        result = ec.build_events([visual, audio])
        self.assertEqual(len(result.events), 1)
        event = result.events[0]
        self.assertEqual((event.start, event.end), (2.75, 3.5))
        self.assertEqual(event.chunk_ids, ["chunk-000000", "chunk-000001"])
        self.assertEqual(
            [(item["signal"], item["start"], item["end"]) for item in event.observations],
            [
                ("audio_level_change", 2.75, 3.0),
                ("visual_scene_change", 3.0, 3.5),
            ],
        )

    def test_unrelated_observations_remain_distinct(self):
        plan = make_plan(12.0, 5.0, 1.0)
        first = make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="first")
        second = make_record(plan.chunks[2], [scene_change(10.0, 10.5)], evidence_type="visual", variant="second")
        result = ec.build_events([first, second])
        self.assertEqual(len(result.events), 2)
        self.assertEqual([(event.start, event.end) for event in result.events], [(1.0, 1.25), (10.0, 10.5)])

    def test_temporal_gap_parameters_control_splitting(self):
        plan = make_plan(10.0, 10.0, 1.0)
        records = [
            make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="one"),
            make_record(plan.chunks[0], [peak(1.6, 1.85)], variant="two"),
        ]
        merged = ec.build_events(records)
        split = ec.build_events(records, config={"gap_tolerance": 0.1, "cross_chunk_gap": 0.1})
        self.assertEqual(len(merged.events), 1)
        self.assertEqual(len(split.events), 2)

    def test_audio_only_and_visual_only_events_are_valid(self):
        plan = make_plan(10.0, 4.0, 0.0)
        audio = ec.build_events([make_record(plan.chunks[0], [peak(2.0, 2.25)])])
        visual = ec.build_events(
            [make_record(plan.chunks[0], [scene_change(2.0, 2.5)], evidence_type="visual")]
        )
        self.assertEqual(len(audio.events), 1)
        self.assertEqual(len(visual.events), 1)
        self.assertEqual(audio.events[0].certainty["signals"], ["audio"])
        self.assertEqual(visual.events[0].certainty["signals"], ["visual"])

    def test_missing_audio_or_visual_evidence_is_honest(self):
        plan = make_plan(10.0, 4.0, 0.0)
        absence = ec.build_events(
            [
                make_record(plan.chunks[0], status=ev.EvidenceStatus.NO_AUDIO.value, variant="no-audio"),
                make_record(
                    plan.chunks[0],
                    status=ev.EvidenceStatus.NO_VIDEO.value,
                    evidence_type="visual",
                    variant="no-video",
                ),
            ]
        )
        self.assertEqual(absence.events, [])
        self.assertTrue(any("no observations" in item for item in absence.diagnostics))
        mixed = ec.build_events(
            [
                make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="audio"),
                make_record(
                    plan.chunks[0],
                    status=ev.EvidenceStatus.NO_VIDEO.value,
                    evidence_type="visual",
                    variant="no-video",
                ),
            ]
        )
        self.assertEqual(len(mixed.events), 1)
        self.assertEqual(mixed.events[0].certainty["signals"], ["audio"])

    def test_duplicate_observations_are_removed(self):
        plan = make_plan(10.0, 10.0, 1.0)
        records = [
            make_record(plan.chunks[0], [peak(2.0, 2.25)], variant="one"),
            make_record(plan.chunks[0], [peak(2.0, 2.25, rms=0.9)], variant="two"),
        ]
        result = ec.build_events(records)
        self.assertEqual(result.duplicate_observations_dropped, 1)
        self.assertEqual(result.observation_count, 1)
        self.assertEqual(len(result.events[0].observations), 1)

    def test_duplicate_chunk_overlap_observations_are_not_counted_twice(self):
        first_chunk = custom_chunk(0, "chunk-000000", 0.0, 4.25, 0.0, 4.25)
        second_chunk = custom_chunk(1, "chunk-000001", 3.75, 9.0, 3.75, 9.0)
        records = [
            make_record(first_chunk, [peak(3.75, 4.0)], variant="first"),
            make_record(second_chunk, [peak(3.75, 4.0)], variant="second"),
        ]
        result = ec.build_events(records)
        self.assertEqual(result.duplicate_observations_dropped, 1)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].observations[0]["start"], 3.75)

    def test_cross_chunk_event_is_not_fragmented_at_the_boundary(self):
        plan = make_plan(10.0, 4.0, 1.0)
        records = [
            make_record(plan.chunks[0], [peak(2.8, 3.0)], variant="one"),
            make_record(plan.chunks[1], [peak(3.0, 3.2)], variant="two"),
        ]
        result = ec.build_events([records[1], records[0]])
        self.assertEqual(len(result.events), 1)
        event = result.events[0]
        self.assertEqual((event.start, event.end), (2.8, 3.2))
        self.assertEqual(event.chunk_ids, ["chunk-000000", "chunk-000001"])
        self.assertTrue(event.continuity["cross_chunk"])

    def test_event_can_span_multiple_chunks(self):
        plan = make_plan(10.0, 4.0, 1.0)
        records = [
            make_record(plan.chunks[0], [peak(2.8, 3.0)], variant="one"),
            make_record(plan.chunks[1], [peak(3.0, 3.2)], variant="two"),
            make_record(plan.chunks[1], [peak(5.8, 6.0)], variant="three"),
            make_record(plan.chunks[2], [peak(6.0, 6.2)], variant="four"),
        ]
        result = ec.build_events(records, config={"gap_tolerance": 3.0, "cross_chunk_gap": 3.1})
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].chunk_ids, ["chunk-000000", "chunk-000001", "chunk-000002"])

    def test_partial_coverage_gap_blocks_false_continuity(self):
        plan = make_plan(12.0, 5.0, 1.0)
        session = session_with(plan, completed=["chunk-000000", "chunk-000002"])
        records = [
            make_record(plan.chunks[0], [peak(3.8, 4.0)], variant="one"),
            make_record(plan.chunks[2], [peak(8.0, 8.2)], variant="two"),
        ]
        result = ec.build_events(
            records,
            session=session,
            config={"gap_tolerance": 10.0, "cross_chunk_gap": 10.0},
        )
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.coverage_gap_count, 1)
        self.assertTrue(all(event.coverage["status"] == "incomplete" for event in result.events))
        self.assertTrue(any(event.continuity["blocked_by_gaps"] for event in result.events))

    def test_failed_chunks_do_not_claim_continuity(self):
        plan = make_plan(12.0, 5.0, 1.0)
        session = session_with(plan, completed=["chunk-000000", "chunk-000002"], failed=["chunk-000001"])
        records = [
            make_record(plan.chunks[0], [peak(3.8, 4.0)], variant="one"),
            make_record(plan.chunks[2], [peak(8.0, 8.2)], variant="two"),
        ]
        result = ec.build_events(
            records,
            session=session,
            config={"gap_tolerance": 10.0, "cross_chunk_gap": 10.0},
        )
        self.assertEqual(len(result.events), 2)
        self.assertTrue(any(event.coverage["failed_chunks"] for event in result.events))
        self.assertTrue(all(event.status == "incomplete" for event in result.events))

    def test_deterministic_construction_is_independent_of_input_order(self):
        plan = make_plan(10.0, 4.0, 0.0)
        records = [
            make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="one"),
            make_record(plan.chunks[0], [scene_change(1.2, 1.4)], evidence_type="visual", variant="two"),
        ]
        first = ec.build_events(records)
        second = ec.build_events(list(reversed(records)))
        self.assertEqual(
            [event.to_dict() for event in first.events],
            [event.to_dict() for event in second.events],
        )

    def test_duration_limit_splits_without_discarding_observations(self):
        plan = make_plan(20.0, 20.0, 1.0)
        points = [(0.5 + index * 0.5, 0.2) for index in range(10)]
        record = make_record(plan.chunks[0], measurements=audio_windows(points))
        result = ec.build_events(record and [record], config={"max_event_seconds": 1.0, "gap_tolerance": 1.0})
        self.assertGreater(len(result.events), 1)
        self.assertEqual(result.observation_count, 10)
        self.assertTrue(any("exceeded limit" in item for item in result.diagnostics))
        counts = sorted(len(event.observations) for event in result.events)
        self.assertEqual(sum(counts), 10)

    def test_duration_limit_diagnostics_are_not_cumulative(self):
        plan = make_plan(20.0, 20.0, 1.0)
        points = [(0.5 + index * 0.5, 0.2) for index in range(10)]
        record = make_record(plan.chunks[0], measurements=audio_windows(points))
        result = ec.build_events([record], config={"max_event_seconds": 1.0, "gap_tolerance": 1.0})
        per_event = [len(list(event.diagnostics)) for event in result.events]
        self.assertGreater(len(result.events), 1)
        self.assertTrue(all(count <= 1 for count in per_event))
        self.assertLessEqual(sum(per_event), len(result.events))
        self.assertTrue(any("exceeded limit" in item for item in result.diagnostics))

    def test_buildup_core_and_aftermath_are_represented_when_supported(self):
        plan = make_plan(10.0, 10.0, 1.0)
        audio = make_record(
            plan.chunks[0],
            [level_change(2.0, 2.25)],
            measurements=audio_windows([(1.0, 0.1)]),
            variant="audio",
        )
        visual = make_record(
            plan.chunks[0],
            [scene_change(2.3, 2.5)],
            measurements=visual_samples([(3.0, 10.0)]),
            evidence_type="visual",
            variant="visual",
        )
        event = ec.build_events([audio, visual]).events[0]
        self.assertEqual(event.structure["core"]["status"], "supported")
        self.assertEqual(event.structure["buildup"]["status"], "supported")
        self.assertEqual(event.structure["aftermath"]["status"], "supported")
        self.assertEqual(event.structure["core"]["start"], 2.0)
        self.assertEqual(event.structure["core"]["end"], 2.5)

    def test_uncertain_classification_when_no_clear_onset_exists(self):
        plan = make_plan(10.0, 10.0, 1.0)
        record = make_record(plan.chunks[0], measurements=audio_windows([(1.0, 0.1), (2.0, 0.1)]))
        event = ec.build_events([record]).events[0]
        self.assertEqual(event.structure["core"]["status"], "uncertain")
        self.assertEqual(event.structure["buildup"]["status"], "unavailable")
        self.assertEqual(event.structure["aftermath"]["status"], "unavailable")

    def test_invalid_evidence_is_skipped_with_a_diagnostic(self):
        plan = make_plan(10.0, 4.0, 0.0)
        valid = make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="valid")
        malformed = {"bad": "record"}
        outside = make_record(plan.chunks[0], [peak(9.0, 9.25)], variant="outside")
        result = ec.build_events([valid, malformed, outside])
        self.assertEqual(len(result.events), 1)
        self.assertTrue(any("ignored invalid evidence" in item for item in result.diagnostics))
        self.assertTrue(any("outside the evidence core" in item for item in result.diagnostics))

    def test_corrupt_or_malformed_data_does_not_crash(self):
        result = ec.build_events([None, "bad", {}, []])
        self.assertEqual(result.events, [])
        self.assertGreaterEqual(len(result.diagnostics), 4)

    def test_long_timeline_planning_does_not_decode_media(self):
        plan = make_plan(3600.0, 600.0, 5.0)
        self.assertEqual(len(plan.chunks), 7)
        records = [
            make_record(
                chunk,
                [peak(chunk.core_start + 0.1, chunk.core_start + 0.35)],
                variant=f"chunk-{chunk.index}",
            )
            for chunk in plan.chunks
        ]
        started = time.perf_counter()
        result = ec.build_events(records)
        elapsed = time.perf_counter() - started
        self.assertEqual(result.observation_count, 7)
        self.assertEqual(len(result.events), 7)
        self.assertLess(elapsed, 5.0)

    def test_memory_conscious_processing_preserves_all_observations(self):
        plan = make_plan(5000.0, 5000.0, 1.0)
        points = [(0.25 + index * 0.5, 0.2) for index in range(5000)]
        record = make_record(plan.chunks[0], measurements=audio_windows(points))
        result = ec.build_events(record and [record], config={"max_event_seconds": 10000.0})
        self.assertEqual(result.observation_count, 5000)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(len(result.events[0].observations), 5000)

    def test_event_serialization_and_validation_round_trip(self):
        plan = make_plan(10.0, 4.0, 0.0)
        result = ec.build_events([make_record(plan.chunks[0], [peak(1.0, 1.25)])])
        event = result.events[0]
        document = json.loads(json.dumps(event.to_dict(), allow_nan=False))
        restored = ce.ContextEvent.from_dict(document)
        self.assertEqual(restored.to_dict(), document)
        document["event_id"] = "0" * 64
        with self.assertRaises(ValueError):
            ce.ContextEvent.from_dict(document)

    def test_timestamps_match_source_observation_bounds(self):
        plan = make_plan(10.0, 4.0, 0.0)
        result = ec.build_events([make_record(plan.chunks[0], [peak(1.125, 1.375)])])
        self.assertEqual((result.events[0].start, result.events[0].end), (1.125, 1.375))
        self.assertEqual(
            (result.events[0].observations[0]["start"], result.events[0].observations[0]["end"]),
            (1.125, 1.375),
        )

    def test_stage2_session_bridge_uses_chunk_coverage(self):
        plan = make_plan(10.0, 4.0, 1.0)
        session = session_with(plan, completed=[chunk.chunk_id for chunk in plan.chunks])
        records_by_chunk = {
            plan.chunks[0].chunk_id: [make_record(plan.chunks[0], [peak(2.8, 3.0)], variant="one")],
            plan.chunks[1].chunk_id: [make_record(plan.chunks[1], [peak(3.0, 3.2)], variant="two")],
        }
        result = ec.build_events_from_session(session, records_by_chunk)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].coverage["status"], "verified")
        self.assertEqual(result.events[0].coverage["source"], "session")

    def test_source_mismatch_is_skipped(self):
        plan = make_plan(10.0, 4.0, 0.0)
        valid = make_record(plan.chunks[0], [peak(1.0, 1.25)], variant="valid")
        foreign = make_record(
            plan.chunks[0],
            [peak(1.1, 1.35)],
            variant="foreign",
            source={"path": "other.mp4", "size": 99},
        )
        result = ec.build_events([valid, foreign])
        self.assertEqual(result.observation_count, 1)
        self.assertTrue(any("different source" in item for item in result.diagnostics))

    def test_events_contain_no_score_or_semantic_decision(self):
        plan = make_plan(10.0, 4.0, 0.0)
        result = ec.build_events([make_record(plan.chunks[0], [peak(1.0, 1.25)])])
        self.assertFalse(contains_forbidden_key(result.to_dict()))

    def test_invalid_configuration_is_rejected(self):
        for config in (
            {"gap_tolerance": -1.0},
            {"max_event_seconds": 0.0},
            {"context_seconds": -0.1},
            {"active_visual_threshold": 0.0},
            {"duplicate_tolerance": -0.01},
            {"gap_tolerance": "bad"},
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                ec.ContinuityConfig.from_mapping(config)


if __name__ == "__main__":
    unittest.main()
