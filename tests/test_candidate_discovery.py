import copy
import itertools
import unittest

import candidate_discovery as cd
import candidate_models as cm
import context_events as ce
import event_continuity as ec
import evidence as ev
import timeline

SOURCE = {"path": "sample.mp4", "size": 10}


def make_event(
    start,
    end,
    *,
    tag="a",
    evidence_type="audio",
    signal="audio_peak",
    status="constructed",
    certainty="single_signal",
    verified=None,
    gaps=None,
    failed_chunks=None,
    chunk_id="chunk-000000",
    cross_chunk=False,
    structure=None,
):
    verified = [(0.0, 20.0)] if verified is None else verified
    default_structure = {"buildup": "unavailable", "core": "supported", "aftermath": "unavailable"}
    event = ce.ContextEvent(
        source_identity=dict(SOURCE),
        status=status,
        start=start,
        end=end,
        chunk_ids=[chunk_id],
        evidence_refs=[
            {
                "record_id": f"record-{tag}",
                "evidence_type": evidence_type,
                "chunk_id": chunk_id,
                "status": "ok",
            }
        ],
        observations=[
            {
                "observation_id": f"obs-{tag}",
                "signal": signal,
                "start": start,
                "end": end,
                "strength": 0.4,
                "details": {},
            }
        ],
        continuity={
            "cross_chunk": cross_chunk,
            "chunk_order": [chunk_id],
            "links": [],
            "merged_fragments": 1,
            "blocked_by_gaps": [],
        },
        structure={
            name: {"status": value, "reason": "test", "signals": [], "evidence_refs": []}
            for name, value in (structure or default_structure).items()
        },
        coverage={
            "status": "incomplete" if failed_chunks or gaps else "verified",
            "verified_intervals": [{"start": a, "end": b} for a, b in verified],
            "gaps": [{"start": a, "end": b} for a, b in (gaps or [])],
            "failed_chunks": list(failed_chunks or []),
            "missing_chunks": [],
        },
        certainty={"level": certainty, "signals": [evidence_type], "reasons": []},
    )
    return event.validate().to_dict()


def make_plan(duration=20.0, chunk_size=5.0, overlap=1.0):
    return timeline.plan_timeline(duration, chunk_size, overlap)


def make_record(chunk, events, *, evidence_type="audio", variant="a", status="ok"):
    return ev.EvidenceRecord.create(
        evidence_type,
        dict(SOURCE),
        chunk,
        {"variant": variant},
        status,
        {},
        copy.deepcopy(events),
        [],
    )


class DiscoveryConfigTests(unittest.TestCase):
    def test_defaults_are_valid_and_serializable(self):
        config = cd.DiscoveryConfig.from_mapping(None)
        self.assertEqual(config.context_seconds, 1.0)
        self.assertEqual(config.max_candidate_seconds, 30.0)
        self.assertIn("context_seconds", config.to_dict())

    def test_mapping_overrides_and_bounds(self):
        config = cd.DiscoveryConfig.from_mapping({"context_seconds": 2.0, "combination_gap": 0.5})
        self.assertEqual(config.context_seconds, 2.0)
        self.assertEqual(config.combination_gap, 0.5)
        with self.assertRaises(ValueError):
            cd.DiscoveryConfig.from_mapping({"context_seconds": -1.0})
        with self.assertRaises(ValueError):
            cd.DiscoveryConfig.from_mapping({"context_seconds": 5.0, "max_context_seconds": 1.0})


class CandidateDiscoveryTests(unittest.TestCase):
    def test_single_event_produces_exact_core_window(self):
        event = make_event(4.0, 4.5)
        result = cd.discover_candidates([event])
        core = [item for item in result.candidates if item.discovery["basis"] == "core"]
        self.assertEqual(len(core), 1)
        self.assertEqual((core[0].start, core[0].end, core[0].duration), (4.0, 4.5, 0.5))
        self.assertEqual(core[0].event_ids, [core[0].support["events"][0]["event_id"]])
        self.assertEqual(result.event_count, 1)

    def test_context_window_uses_verified_intervals(self):
        event = make_event(4.0, 4.5)
        result = cd.discover_candidates([event])
        context = [item for item in result.candidates if item.discovery["basis"] == "context"]
        self.assertEqual(len(context), 1)
        self.assertEqual((context[0].start, context[0].end), (3.0, 5.5))
        self.assertEqual(context[0].discovery["context_before"]["status"], "supported")
        self.assertEqual(context[0].discovery["context_after"]["status"], "supported")
        self.assertEqual(result.context_windows, 1)

    def test_gap_blocks_context_extension(self):
        event = make_event(6.0, 6.5, verified=[(6.0, 6.5)], gaps=[(4.0, 6.0)])
        result = cd.discover_candidates([event])
        context = [item for item in result.candidates if item.discovery["basis"] == "context"]
        self.assertEqual(context, [])
        self.assertEqual(result.core_windows, 1)

    def test_failed_interval_is_not_positive_evidence(self):
        event = make_event(4.0, 4.5, failed_chunks=["chunk-000001"])
        result = cd.discover_candidates([event])
        self.assertTrue(result.candidates)
        self.assertEqual(result.candidates[0].status, cm.CandidateStatus.INCOMPLETE.value)
        self.assertEqual(result.candidates[0].certainty["level"], "incomplete")
        self.assertTrue(any("coverage is incomplete" in reason for reason in result.candidates[0].certainty["reasons"]))

    def test_failed_evidence_reference_is_not_positive(self):
        event = ce.ContextEvent.from_dict(make_event(4.0, 4.5))
        event.evidence_refs[0]["status"] = "failed"
        result = cd.discover_candidates([event.validate()])
        self.assertTrue(result.candidates)
        candidate = result.candidates[0]
        self.assertEqual(candidate.status, cm.CandidateStatus.UNCERTAIN.value)
        self.assertEqual(candidate.certainty["level"], "weak")
        self.assertEqual(candidate.support["positive_evidence_count"], 0)
        self.assertEqual(candidate.support["non_positive_evidence_count"], 1)

    def test_missing_modality_does_not_fabricate_evidence(self):
        event = make_event(4.0, 4.5, evidence_type="audio")
        result = cd.discover_candidates([event])
        types = {item["evidence_type"] for candidate in result.candidates for item in candidate.evidence_refs}
        self.assertEqual(types, {"audio"})
        self.assertTrue(all("visual" not in candidate.certainty["signals"] for candidate in result.candidates))

    def test_mixed_signals_report_multi_signal_certainty(self):
        audio = make_event(4.0, 4.5, tag="audio", evidence_type="audio", signal="audio_peak", certainty="multi_signal")
        visual = make_event(4.2, 4.7, tag="visual", evidence_type="visual", signal="visual_scene_change")
        result = cd.discover_candidates([visual, audio])
        self.assertTrue(any(item.certainty["level"] == "multi_signal" for item in result.candidates))
        mixed = [item for item in result.candidates if len(item.event_ids) == 2]
        self.assertTrue(mixed)

    def test_distinct_nearby_events_are_preserved(self):
        first = make_event(4.0, 4.3, tag="first")
        second = make_event(4.6, 4.9, tag="second")
        result = cd.discover_candidates([first, second])
        core_windows = [item for item in result.candidates if item.discovery["basis"] == "core"]
        self.assertEqual(len(core_windows), 2)
        self.assertEqual([item.event_ids for item in core_windows], [[first_id(first)], [first_id(second)]])

    def test_combination_window_for_connected_sequence(self):
        events = [
            make_event(4.0, 4.3, tag="one"),
            make_event(4.6, 4.9, tag="two"),
            make_event(5.2, 5.5, tag="three"),
        ]
        result = cd.discover_candidates(events)
        combined = [item for item in result.candidates if item.discovery["basis"] == "combination"]
        self.assertEqual(len(combined), 1)
        self.assertEqual((combined[0].start, combined[0].end), (4.0, 5.5))
        self.assertEqual(len(combined[0].event_ids), 3)
        self.assertEqual(combined[0].relationships["cross_chunk"], False)

    def test_coverage_gap_blocks_combination(self):
        first = make_event(3.5, 3.8, tag="first", verified=[(0.0, 4.0), (6.0, 20.0)], gaps=[(4.0, 6.0)])
        second = make_event(6.2, 6.5, tag="second", verified=[(0.0, 4.0), (6.0, 20.0)], gaps=[(4.0, 6.0)])
        result = cd.discover_candidates([first, second], config={"combination_gap": 3.0})
        self.assertEqual(result.combination_windows, 0)
        self.assertEqual(result.core_windows, 2)

    def test_cross_chunk_event_keeps_chunk_provenance(self):
        event = make_event(4.0, 4.5, chunk_id="chunk-000001", cross_chunk=True)
        result = cd.discover_candidates([event])
        self.assertTrue(result.candidates)
        self.assertEqual(result.candidates[0].relationships["chunk_ids"], ["chunk-000001"])
        self.assertTrue(result.candidates[0].relationships["cross_chunk"])

    def test_real_stage4_events_are_consumed(self):
        plan = make_plan(10.0, 5.0, 1.0)
        record = make_record(
            plan.chunks[0],
            [{"type": "peak", "start": 1.0, "end": 1.25, "rms": 0.3}],
        )
        events = ec.build_events([record], plan=plan).events
        self.assertEqual(len(events), 1)
        result = cd.discover_candidates(events)
        self.assertTrue(result.candidates)
        self.assertEqual(result.candidates[0].event_ids, [events[0].event_id])

    def test_long_timeline_has_no_candidate_cap(self):
        events = [make_event(10.0 * index, 10.0 * index + 0.5, tag=f"e{index}") for index in range(60)]
        result = cd.discover_candidates(events)
        self.assertEqual(result.event_count, 60)
        self.assertEqual(result.core_windows, 60)
        self.assertGreaterEqual(len(result.candidates), 60)
        self.assertTrue(all(item.end <= item.parameters["max_candidate_seconds"] + item.start for item in result.candidates))

    def test_discovery_is_deterministic_for_reordered_input(self):
        events = [
            make_event(4.0, 4.3, tag="one"),
            make_event(10.0, 10.3, tag="two"),
            make_event(4.6, 4.9, tag="three"),
        ]
        forward = cd.discover_candidates(events)
        reverse = cd.discover_candidates(list(reversed(events)))
        self.assertEqual(
            [item.to_dict() for item in forward.candidates],
            [item.to_dict() for item in reverse.candidates],
        )

    def test_empty_and_invalid_inputs_are_honest(self):
        empty = cd.discover_candidates([])
        self.assertEqual(empty.candidates, [])
        self.assertTrue(any("no usable" in item for item in empty.diagnostics))
        broken = cd.discover_candidates([{"not": "an event"}, 42, make_event(4.0, 4.5)])
        self.assertTrue(any("invalid event" in item for item in broken.diagnostics))
        self.assertEqual(broken.event_count, 1)

    def test_cancellation_returns_partial_result(self):
        events = [make_event(index * 2.0, index * 2.0 + 0.5, tag=f"e{index}") for index in range(8)]
        counter = itertools.count()
        result = cd.discover_candidates(events, cancel=lambda: next(counter) == 3)
        self.assertTrue(result.cancelled)
        self.assertTrue(any("cancelled" in item for item in result.diagnostics))
        self.assertLess(result.event_count, len(events))
        self.assertTrue(result.candidates)

    def test_duration_bounds_prevent_oversized_windows(self):
        events = [
            make_event(1.0 + index, 1.2 + index, tag=f"e{index}") for index in range(60)
        ]
        result = cd.discover_candidates(
            events,
            config={"combination_gap": 1.0, "max_candidate_seconds": 5.0},
        )
        self.assertTrue(all(item.duration <= 5.0 + 1e-6 for item in result.candidates))
        combinations = [item for item in result.candidates if item.discovery["basis"] == "combination"]
        self.assertTrue(combinations)
        covered = {event_id for item in combinations for event_id in item.event_ids}
        self.assertEqual(covered, {first_id(event) for event in events})

    def test_source_identity_mismatch_is_skipped(self):
        first = make_event(4.0, 4.5, tag="first")
        other = make_event(6.0, 6.5, tag="other")
        other["source_identity"] = {"path": "other.mp4"}
        other["event_id"] = ""
        result = cd.discover_candidates([first, other])
        self.assertEqual(result.event_count, 1)
        self.assertTrue(any("different source" in item for item in result.diagnostics))

    def test_explicit_source_identity_is_honoured(self):
        result = cd.discover_candidates([make_event(4.0, 4.5)], source_identity=SOURCE)
        self.assertTrue(result.candidates)
        self.assertEqual(result.candidates[0].source_identity, SOURCE)


def first_id(event):
    return ce.ContextEvent.from_dict(event).event_id


if __name__ == "__main__":
    unittest.main()
