import copy
import itertools
import json
import unittest
from unittest import mock

import candidate_models as cm
import candidate_ranking as cr
import event_continuity as ec
import evidence as ev
import timeline

SOURCE = {"path": "sample.mp4", "size": 10}
FORBIDDEN_KEYS = {"viral", "viral_score", "viral_probability", "semantic_label", "clip_selection", "selected"}


def support_for(
    event_id,
    *,
    signals=("audio_peak",),
    strengths=None,
    evidence_types=("audio",),
    non_positive=(),
    structure=None,
    continuity=None,
    coverage=None,
):
    resolved_strengths = dict(strengths or {})
    for signal in signals:
        resolved_strengths.setdefault(signal, 0.5 if signal.startswith("audio") else 30.0)
    default_structure = {"buildup": "unavailable", "core": "supported", "aftermath": "unavailable"}
    return {
        "event_id": event_id,
        "status": "constructed",
        "start": 0.0,
        "end": 1.0,
        "signals": list(signals),
        "max_strengths": resolved_strengths,
        "evidence_types": list(evidence_types),
        "non_positive_refs": list(non_positive),
        "structure": dict(structure or default_structure),
        "continuity": dict(
            continuity or {"cross_chunk": False, "chunk_order": [], "links": 1, "merged_fragments": 1}
        ),
        "coverage": dict(coverage or {"status": "verified", "failed_chunks": [], "missing_chunks": []}),
        "certainty_level": "single_signal",
    }


def make_candidate(
    start,
    end,
    *,
    tag="a",
    event_ids=None,
    supports=None,
    evidence_types=None,
    basis="core",
    status=cm.CandidateStatus.DISCOVERED.value,
    parameters=None,
    coverage=None,
):
    ids = list(event_ids or [f"event-{tag}"])
    types = list(evidence_types or ["audio"])
    resolved_supports = list(supports or [support_for(ids[0], evidence_types=types)])
    if coverage is not None:
        for item in resolved_supports:
            item["coverage"] = dict(coverage)
    refs = [
        {
            "record_id": f"record-{tag}-{index}",
            "evidence_type": evidence_type,
            "chunk_id": f"chunk-{index:06d}",
            "status": "ok",
            "positive": True,
        }
        for index, evidence_type in enumerate(types)
    ]
    return cm.ClipCandidate(
        source_identity=dict(SOURCE),
        status=status,
        start=start,
        end=end,
        duration=round(end - start, 6),
        event_ids=ids,
        evidence_refs=refs,
        relationships={"basis": "stage4_event_continuity", "event_ids": ids},
        discovery={"method": cm.DISCOVERY_METHOD, "basis": basis, "reason": "test"},
        support={"events": resolved_supports},
        certainty={"level": "single_signal", "signals": types, "reasons": []},
        validation={"status": "valid", "checks": ["interval"]},
        parameters=dict(parameters or {"context_seconds": 1.0}),
    ).validate()


def strong_support(event_id):
    return support_for(
        event_id,
        signals=("audio_peak", "visual_scene_change"),
        evidence_types=("audio", "visual"),
        structure={"buildup": "supported", "core": "supported", "aftermath": "supported"},
        continuity={"cross_chunk": True, "chunk_order": ["chunk-0", "chunk-1"], "links": 3, "merged_fragments": 2},
    )


def weak_support(event_id):
    return support_for(
        event_id,
        signals=(),
        evidence_types=(),
        structure={"buildup": "unavailable", "core": "uncertain", "aftermath": "unavailable"},
        coverage={"status": "incomplete", "failed_chunks": ["chunk-9"], "missing_chunks": []},
    )


def has_forbidden_key(value):
    if isinstance(value, dict):
        if any(str(key).lower() in FORBIDDEN_KEYS for key in value):
            return True
        return any(has_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(has_forbidden_key(item) for item in value)
    return False


class RankingConfigTests(unittest.TestCase):
    def test_default_weights_are_documented_and_normalisable(self):
        config = cr.RankingConfig.from_mapping(None)
        self.assertAlmostEqual(sum(config.weights.values()), 1.0)
        self.assertEqual(config.weights["evidence_coverage"], 0.17)

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            cr.RankingConfig.from_mapping({"weights": {"unknown": 1.0}})
        with self.assertRaises(ValueError):
            cr.RankingConfig.from_mapping({"weights": {"audio_activity": -1.0}})
        with self.assertRaises(ValueError):
            cr.RankingConfig.from_mapping({"duplicate_iou": 2.0})
        with self.assertRaises(ValueError):
            cr.RankingConfig.from_mapping({"preferred_min_seconds": 10.0, "preferred_max_seconds": 1.0})


class CandidateRankingTests(unittest.TestCase):
    def test_ranking_assigns_bounded_scores_and_ranks(self):
        weak = make_candidate(6.0, 6.5, tag="weak", supports=[weak_support("weak")])
        strong = make_candidate(1.0, 2.0, tag="strong", supports=[strong_support("strong")])
        result = cr.build_ranking([weak, strong])
        self.assertEqual(len(result.candidates), 2)
        self.assertEqual([item.ranking["rank"] for item in result.candidates], [1, 2])
        self.assertGreater(result.candidates[0].ranking["score"], result.candidates[1].ranking["score"])
        self.assertTrue(all(0.0 <= item.ranking["score"] <= 1.0 for item in result.candidates))
        self.assertTrue(all(item.status == cm.CandidateStatus.RANKED.value for item in result.candidates))

    def test_ranking_is_deterministic(self):
        candidates = [
            make_candidate(1.0, 1.5, tag="one", supports=[strong_support("one")]),
            make_candidate(8.0, 8.5, tag="two", supports=[weak_support("two")]),
        ]
        first = cr.build_ranking(candidates)
        second = cr.build_ranking(list(reversed(candidates)))
        self.assertEqual(first.to_dict(), second.to_dict())

    def test_global_ranking_beats_chunk_local_ordering(self):
        medium_first = make_candidate(1.0, 2.0, tag="m1")
        medium_second = make_candidate(2.5, 3.5, tag="m2")
        strong_late = make_candidate(90.0, 91.0, tag="late", supports=[strong_support("late")])
        result = cr.build_ranking([medium_first, medium_second, strong_late])
        self.assertEqual(result.candidates[0].candidate_id, strong_late.candidate_id)
        self.assertTrue(result.candidates[0].ranking["global"])

    def test_overlap_penalty_is_explained(self):
        first = make_candidate(1.0, 3.0, tag="first", event_ids=["shared"])
        second = make_candidate(1.5, 3.5, tag="second", event_ids=["shared"])
        result = cr.build_ranking([first, second])
        penalised = [item for item in result.candidates if item.ranking["penalties"]]
        self.assertEqual(len(penalised), 1)
        penalty = penalised[0].ranking["penalties"][0]
        self.assertEqual(penalty["kind"], "temporal_overlap")
        self.assertIn("overlap_iou", penalty["evidence"])

    def test_region_crowding_prevents_one_area_dominating(self):
        candidates = [
            make_candidate(1.0 + index, 1.5 + index, tag=f"c{index}") for index in range(5)
        ]
        result = cr.build_ranking(candidates)
        crowding = [
            item
            for item in result.candidates
            if any(entry["kind"] == "region_crowding" for entry in item.ranking["penalties"])
        ]
        self.assertTrue(crowding)
        self.assertIn("region=", crowding[0].ranking["penalties"][0]["evidence"])

    def test_near_duplicates_are_marked_discarded_with_reasons(self):
        first = make_candidate(
            1.0,
            2.0,
            tag="first",
            event_ids=["shared"],
            supports=[strong_support("shared")],
        )
        duplicate = make_candidate(
            1.0,
            2.0,
            tag="duplicate",
            event_ids=["shared"],
            evidence_types=["audio", "visual"],
        )
        self.assertNotEqual(first.candidate_id, duplicate.candidate_id)
        result = cr.build_ranking([first, duplicate])
        self.assertEqual(len(result.discarded), 1)
        self.assertEqual(result.discarded[0]["candidate_id"], duplicate.candidate_id)
        self.assertEqual(result.discarded[0]["duplicate_of"], first.candidate_id)
        self.assertTrue(result.discarded[0]["reason"])
        self.assertEqual([item.candidate_id for item in result.candidates], [first.candidate_id])
        self.assertTrue(any("discarded" in item for item in result.diagnostics))

    def test_distinct_nearby_events_are_not_discarded(self):
        first = make_candidate(1.0, 2.0, tag="first", event_ids=["a"])
        second = make_candidate(1.1, 2.1, tag="second", event_ids=["b"])
        result = cr.build_ranking([first, second])
        self.assertEqual(result.discarded, [])
        self.assertEqual(len(result.candidates), 2)

    def test_duration_constraint_is_optional_and_explained(self):
        short = make_candidate(1.0, 2.0, tag="short")
        long = make_candidate(4.0, 12.0, tag="long")
        without = cr.build_ranking([short, long])
        self.assertTrue(
            all("duration_fit" not in item.quality["components"] for item in without.candidates)
        )
        with_config = cr.build_ranking(
            [short, long],
            config={"preferred_min_seconds": 1.0, "preferred_max_seconds": 3.0},
        )
        scores = {item.candidate_id: item.ranking["score"] for item in with_config.candidates}
        self.assertGreater(scores[short.candidate_id], scores[long.candidate_id])
        self.assertTrue(
            any("duration_fit" in item.quality["components"] for item in with_config.candidates)
        )

    def test_weak_and_uncertain_evidence_score_lower(self):
        weak = make_candidate(1.0, 1.5, tag="weak", supports=[weak_support("weak")])
        strong = make_candidate(4.0, 5.0, tag="strong", supports=[strong_support("strong")])
        result = cr.build_ranking([weak, strong])
        scores = {item.candidate_id: item.ranking["score"] for item in result.candidates}
        self.assertGreater(scores[strong.candidate_id], scores[weak.candidate_id])

    def test_coverage_gap_lowers_score(self):
        verified = make_candidate(1.0, 2.0, tag="verified")
        incomplete = make_candidate(
            5.0,
            6.0,
            tag="incomplete",
            coverage={"status": "incomplete", "failed_chunks": [], "missing_chunks": []},
        )
        result = cr.build_ranking([verified, incomplete])
        scores = {item.candidate_id: item.ranking["score"] for item in result.candidates}
        self.assertGreater(scores[verified.candidate_id], scores[incomplete.candidate_id])

    def test_missing_modality_omits_component(self):
        audio_only = make_candidate(1.0, 2.0, tag="audio", evidence_types=["audio"])
        result = cr.build_ranking([audio_only])
        candidate = result.candidates[0]
        self.assertIn("visual_change", candidate.quality["omitted"])
        self.assertNotIn("visual_change", candidate.quality["components"])
        self.assertTrue(any("omitted visual_change" in item for item in result.diagnostics))

    def test_provenance_survives_ranking(self):
        candidate = make_candidate(
            1.0,
            2.0,
            tag="prov",
            event_ids=["event-a", "event-b"],
            evidence_types=["audio", "visual"],
        )
        result = cr.build_ranking([candidate])
        ranked = result.candidates[0]
        self.assertEqual(ranked.event_ids, ["event-a", "event-b"])
        self.assertEqual(ranked.source_identity, SOURCE)
        self.assertEqual({item["evidence_type"] for item in ranked.evidence_refs}, {"audio", "visual"})
        self.assertEqual(ranked.support, candidate.support)

    def test_large_candidate_set_is_deterministic_and_bounded(self):
        candidates = [
            make_candidate(index * 1.5, index * 1.5 + 0.5, tag=f"c{index}") for index in range(200)
        ]
        first = cr.build_ranking(candidates)
        second = cr.build_ranking(list(reversed(candidates)))
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(len(first.candidates), 200)
        self.assertEqual(
            [item.ranking["rank"] for item in first.candidates], list(range(1, 201))
        )
        self.assertTrue(all(0.0 <= item.ranking["score"] <= 1.0 for item in first.candidates))

    def test_empty_and_invalid_candidates_are_honest(self):
        empty = cr.build_ranking([])
        self.assertEqual(empty.candidates, [])
        self.assertTrue(any("no candidates" in item for item in empty.diagnostics))
        mixed = cr.build_ranking([make_candidate(1.0, 2.0), {"broken": True}, 42])
        self.assertEqual(len(mixed.candidates), 1)
        self.assertEqual(mixed.evaluated_count, 1)
        self.assertTrue(any("invalid candidate" in item for item in mixed.diagnostics))

    def test_cancellation_returns_partial_ranking(self):
        candidates = [make_candidate(1.0 + index * 4.0, 1.5 + index * 4.0, tag=f"c{index}") for index in range(5)]
        counter = itertools.count()
        result = cr.build_ranking(candidates, cancel=lambda: next(counter) == 7)
        self.assertTrue(any("cancelled while scoring" in item for item in result.diagnostics))
        self.assertEqual(result.evaluated_count, 5)
        self.assertTrue(result.candidates)

    def test_scores_are_not_labelled_as_viral_or_semantic(self):
        result = cr.build_ranking([make_candidate(1.0, 2.0)])
        document = result.to_dict()
        self.assertFalse(has_forbidden_key(document))
        self.assertIn("not viral probability", document["candidates"][0]["ranking"]["meaning"])

    def test_end_to_end_discovery_and_ranking(self):
        plan = timeline.plan_timeline(12.0, 6.0, 1.0)
        records = [
            ev.EvidenceRecord.create(
                "audio",
                dict(SOURCE),
                plan.chunks[0],
                {"variant": "audio"},
                "ok",
                {},
                [{"type": "peak", "start": 1.0, "end": 1.25, "rms": 0.4}],
                [],
            ),
            ev.EvidenceRecord.create(
                "visual",
                dict(SOURCE),
                plan.chunks[0],
                {"variant": "visual"},
                "ok",
                {},
                [{"type": "scene_change", "start": 1.1, "end": 1.6, "mean_abs_diff": 35.0}],
                [],
            ),
        ]
        events = ec.build_events(records, plan=plan).events
        result = cr.discover_and_rank(events)
        self.assertTrue(result.candidates)
        self.assertEqual(result.candidates[0].ranking["rank"], 1)
        self.assertTrue(result.candidates[0].event_ids)
        self.assertTrue(all(item.evidence_refs for item in result.candidates))
        self.assertEqual(
            json.loads(json.dumps(result.to_dict()))["candidates"][0]["candidate_id"],
            result.candidates[0].candidate_id,
        )

    def test_ranked_document_is_json_serializable(self):
        document = cr.build_ranking([make_candidate(1.0, 2.0)]).to_dict()
        self.assertEqual(json.loads(json.dumps(document))["parameters"]["weights"]["evidence_coverage"], 0.17)

    def test_input_candidates_are_not_mutated_by_deduplication(self):
        candidate = make_candidate(1.0, 2.0)
        snapshot = copy.deepcopy(candidate.to_dict())
        cr.deduplicate_candidates([candidate])
        self.assertEqual(candidate.to_dict(), snapshot)

    def test_ranking_hashes_each_candidate_once_per_phase(self):
        candidates = [make_candidate(1.0 + index * 0.1, 2.0 + index * 0.1, tag=f"c{index}") for index in range(6)]
        with mock.patch.object(cr, "_candidate_hash", wraps=cr._candidate_hash) as hashed:
            result = cr.build_ranking(candidates)
        self.assertEqual(len(result.candidates), len(candidates))
        self.assertLessEqual(hashed.call_count, len(candidates) * 2)


if __name__ == "__main__":
    unittest.main()
