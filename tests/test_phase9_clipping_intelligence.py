"""Dedicated tests for the isolated Phase 9 clipping intelligence adapter."""
from __future__ import annotations

import copy
import json
import time
import tracemalloc
import unittest
from types import SimpleNamespace

import phase9_clipping_intelligence as p9
import timeline
from timeline_checkpoint import canonical_hash


IDENTITY = {"path": r"B:\SecretClipping\runtime\cache\tmp\phase9-source.mp4", "hash": "phase9-source-hash"}


class FakePipelineResult:
    def __init__(self, report=None, candidates=None, complete=True, cancelled=False):
        self.report = report if report is not None else {}
        self.candidates = candidates if candidates is not None else []
        self.complete = complete
        self.cancelled = cancelled


def record(
    record_id: str,
    evidence_type: str,
    start: float,
    end: float,
    *,
    status: str = "ok",
    measurements=None,
    events=(),
    chunk_id: str = "chunk-0",
) -> dict:
    return {
        "record_id": record_id,
        "evidence_type": evidence_type,
        "chunk_id": chunk_id,
        "chunk_index": 0,
        "start": start,
        "end": end,
        "core_start": start,
        "core_end": end,
        "status": status,
        "measurements": dict(measurements or {}),
        "events": [dict(item) for item in events],
        "errors": [],
        "source_identity": dict(IDENTITY),
    }


def event(event_type: str, start: float, end: float, **extra) -> dict:
    item = {"type": event_type, "start": start, "end": end}
    item.update(extra)
    return item


def event_ref(event_id: str, start: float, end: float, roles=(), chunk_ids=("chunk-0",)) -> dict:
    return {
        "event_id": event_id,
        "start": start,
        "end": end,
        "event_status": "constructed",
        "coverage_status": "supported",
        "chunk_ids": list(chunk_ids),
        "roles": list(roles),
    }


def candidate(
    candidate_id: str,
    start: float,
    end: float,
    *,
    records=(),
    refs=(),
    event_ids=("event-1",),
    ranking_score: float = 0.5,
) -> dict:
    return {
        "candidate_id": candidate_id,
        "start": start,
        "end": end,
        "source_identity": dict(IDENTITY),
        "event_ids": list(event_ids),
        "evidence_records": [dict(item) for item in records],
        "refinement": {
            "candidate_id": candidate_id,
            "provenance": {"ranking_score": ranking_score},
            "contextual_event_refs": [dict(item) for item in refs],
        },
    }


def complete_report(duration: float = 30.0) -> dict:
    return {
        "coverage": {
            "status": "complete",
            "complete": True,
            "total_seconds": duration,
            "covered_seconds": duration,
            "gap_seconds": 0.0,
            "coverage_ratio": 1.0,
            "gaps": [],
        },
        "chunk": {"planned": 1, "processed": 1},
        "retry": {"failed": 0},
        "evidence": {"chunk_results": [{"chunk_id": "chunk-0", "status": "completed", "errors": []}]},
        "diagnostics": [],
    }


def strong_records(start: float = 0.0) -> list[dict]:
    tag = f"{int(start)}"
    return [
        record(
            f"audio-{tag}", "audio", start, start + 12.0,
            measurements={"max_rms": 0.28, "mean_rms": 0.12},
            events=[
                event("quiet_to_loud", start + 1.0, start + 1.5, from_rms=0.01, to_rms=0.25),
                event("peak", start + 3.0, start + 3.25, rms=0.28),
            ],
        ),
        record(
            f"visual-{tag}", "visual", start, start + 12.0,
            measurements={"max_abs_diff": 58.0},
            events=[
                event("scene_change", start + 2.0, start + 2.5),
                event("activity_burst", start + 3.0, start + 3.5),
                event("activity_burst", start + 9.0, start + 9.5),
            ],
        ),
    ]


def result_with(*candidates, duration: float = 30.0, report=None) -> FakePipelineResult:
    return FakePipelineResult(report or complete_report(duration), list(candidates))


class Phase9ConfigTests(unittest.TestCase):
    def test_version_and_method_are_stable(self):
        self.assertEqual(1, p9.PHASE9_VERSION)
        self.assertEqual("final_clipping_intelligence-v1", p9.PHASE9_METHOD)

    def test_default_config_is_valid(self):
        config = p9.IntelligenceConfig.from_mapping(None).validated()
        self.assertEqual(0.25, config.min_duration_seconds)
        self.assertEqual(30.0, config.max_duration_seconds)

    def test_requested_length_drives_duration_bounds(self):
        config = p9.IntelligenceConfig.from_mapping({"requested_length_seconds": 9.0})
        self.assertEqual((4.5, 9.0), config.duration_bounds())

    def test_explicit_min_length_is_preserved(self):
        config = p9.IntelligenceConfig.from_mapping({
            "requested_length_seconds": 12.0,
            "min_length_seconds": 2.0,
        })
        self.assertEqual((2.0, 12.0), config.duration_bounds())

    def test_config_rejects_unknown_keys(self):
        with self.assertRaises(ValueError):
            p9.IntelligenceConfig.from_mapping({"unknown": 1})

    def test_config_rejects_inverted_length_range(self):
        with self.assertRaises(ValueError):
            p9.IntelligenceConfig.from_mapping({"min_length_seconds": 20.0, "max_length_seconds": 10.0})

    def test_config_rejects_invalid_duplicate_thresholds(self):
        with self.assertRaises(ValueError):
            p9.IntelligenceConfig.from_mapping({"duplicate_iou": 0.7, "near_duplicate_iou": 0.9})

    def test_config_serializes_with_bounds(self):
        payload = p9.IntelligenceConfig.from_mapping({"requested_length_seconds": 8.0}).to_dict()
        self.assertEqual([4.0, 8.0], payload["duration_bounds"])
        self.assertEqual(1, payload["schema_version"])


class Phase9CoverageTests(unittest.TestCase):
    def test_complete_coverage_audit(self):
        audit = p9.build_coverage_audit(complete_report(60.0))
        self.assertTrue(audit.complete)
        self.assertEqual(60.0, audit.total_seconds)
        self.assertEqual([], audit.unavailable_regions)

    def test_gap_is_recorded_as_unavailable(self):
        report = complete_report(60.0)
        report["coverage"].update({
            "status": "incomplete",
            "complete": False,
            "covered_seconds": 54.0,
            "gap_seconds": 6.0,
            "coverage_ratio": 0.9,
            "gaps": [{"start": 30.0, "end": 36.0, "reason": "audio failed"}],
        })
        audit = p9.build_coverage_audit(report)
        self.assertFalse(audit.complete)
        self.assertEqual(6.0, audit.gap_seconds)
        self.assertEqual(30.0, audit.unavailable_regions[0]["start"])

    def test_failed_chunk_is_recorded_with_reason(self):
        report = complete_report()
        report["evidence"]["chunk_results"][0].update({
            "status": "failed", "errors": ["ffprobe timeout"]
        })
        audit = p9.build_coverage_audit(report)
        self.assertEqual("failed", audit.unavailable_regions[0]["status"])
        self.assertEqual(["ffprobe timeout"], audit.unavailable_regions[0]["errors"])

    def test_incomplete_coverage_withholds_all_selection(self):
        report = complete_report()
        report["coverage"]["complete"] = False
        report["coverage"]["status"] = "incomplete"
        item = candidate("c1", 1.0, 5.0, records=strong_records(), refs=[event_ref("e1", 1.0, 5.0)])
        result = p9.analyze(result_with(item, report=report), config={"requested_length_seconds": 8.0})
        self.assertEqual([], result.selected)
        self.assertEqual(1, len(result.rejected))
        self.assertTrue(any("coverage" in value for value in result.rejected[0].rejection_reasons))

    def test_cancelled_result_withholds_selection(self):
        item = candidate("c1", 1.0, 5.0, records=strong_records())
        result = p9.analyze(
            FakePipelineResult(complete_report(), [item], complete=False, cancelled=True),
            config={"requested_length_seconds": 8.0},
        )
        self.assertEqual([], result.selected)
        self.assertTrue(any("cancelled" in value for value in result.diagnostics))

    def test_fifteen_hour_timeline_has_no_duration_cap(self):
        plan = timeline.plan_timeline(15.0 * 3600.0, chunk_size=600.0, overlap=5.0)
        self.assertGreater(len(plan.chunks), 80)
        self.assertAlmostEqual(15.0 * 3600.0, plan.chunks[-1].end, places=3)
        audit = p9.build_coverage_audit({
            "coverage": {
                "status": "complete", "complete": True,
                "total_seconds": 15.0 * 3600.0,
                "covered_seconds": 15.0 * 3600.0,
                "gap_seconds": 0.0, "coverage_ratio": 1.0, "gaps": [],
            },
            "chunk": {"planned": len(plan.chunks), "processed": len(plan.chunks)},
        })
        self.assertTrue(audit.complete)
        self.assertAlmostEqual(15.0 * 3600.0, audit.total_seconds, places=3)


class Phase9EvidenceTests(unittest.TestCase):
    def test_usable_and_unusable_evidence_are_distinguished(self):
        records = [
            record("a", "audio", 0.0, 6.0, status="ok"),
            record("v", "visual", 0.0, 6.0, status="failed"),
        ]
        summary, _ = p9.summarize_evidence(records, [], 0.0, 6.0)
        self.assertEqual(2, summary.record_count)
        self.assertEqual(1, summary.usable_count)
        self.assertEqual(["audio"], summary.evidence_types)
        self.assertEqual(0.5, summary.evidence_quality)

    def test_evidence_outside_window_is_ignored(self):
        records = [record("a", "audio", 100.0, 110.0, status="ok")]
        summary, _ = p9.summarize_evidence(records, [], 0.0, 6.0)
        self.assertEqual(0, summary.record_count)

    def test_signal_types_are_collected_from_events(self):
        records = strong_records(0.0)
        summary, features = p9.summarize_evidence(records, [], 0.0, 12.0)
        self.assertIn("quiet_to_loud", summary.event_types)
        self.assertIn("scene_change", summary.event_types)
        self.assertGreater(features["audio_intensity"], 0.8)
        self.assertGreater(features["visual_intensity"], 0.9)

    def test_cross_chunk_reference_is_detected(self):
        refs = [event_ref("e1", 2.0, 6.0, chunk_ids=("chunk-0", "chunk-1"))]
        _, features = p9.summarize_evidence([], refs, 0.0, 10.0)
        self.assertTrue(features["cross_chunk"])

    def test_failed_evidence_is_not_treated_as_support(self):
        records = [record("a", "audio", 0.0, 10.0, status="failed")]
        summary, _ = p9.summarize_evidence(records, [], 0.0, 10.0)
        self.assertEqual([], summary.evidence_types)
        self.assertEqual(["failed"], summary.statuses)


class Phase9StructureAndExceptionalTests(unittest.TestCase):
    def test_temporal_structure_uses_setup_action_reaction_positions(self):
        refs = [
            event_ref("setup", 0.5, 1.5, roles=("buildup",)),
            event_ref("action", 4.0, 5.0, roles=("observation",)),
            event_ref("payoff", 8.0, 9.0, roles=("aftermath",)),
        ]
        structure = p9.assess_structure(refs, {"event_windows": []}, 0.0, 10.0)
        self.assertGreater(structure.phases["setup"], 0)
        self.assertGreater(structure.phases["action"], 0)
        self.assertGreater(structure.phases["reaction"], 0)
        self.assertGreaterEqual(structure.phase_coverage, 0.75)

    def test_structure_without_evidence_reports_limitation(self):
        structure = p9.assess_structure([], {"event_windows": []}, 0.0, 10.0)
        self.assertEqual(0.0, structure.phase_coverage)
        self.assertTrue(structure.diagnostics)

    def test_exceptional_classification_requires_multiple_signals(self):
        summary = p9.EvidenceSummary(2, 2, ["audio", "visual"], ["ok"], ["peak", "scene_change"], 2, 1.0, ["a", "v"])
        structure = p9.assess_structure(
            [event_ref("e1", 0.5, 1.5), event_ref("e2", 4.0, 5.0), event_ref("e3", 8.0, 9.0)],
            {"event_windows": []}, 0.0, 10.0,
        )
        assessment = p9.assess_exceptional(summary, structure, {"cross_chunk": False})
        self.assertEqual("supported", assessment.classification)
        self.assertGreater(assessment.confidence, 0.3)

    def test_weak_signal_is_uncertain_not_fabricated(self):
        summary = p9.EvidenceSummary(1, 1, ["audio"], ["ok"], ["peak"], 1, 1.0, ["a"])
        structure = p9.assess_structure([], {"event_windows": []}, 0.0, 10.0)
        assessment = p9.assess_exceptional(summary, structure, {"cross_chunk": False})
        self.assertEqual("uncertain", assessment.classification)
        self.assertNotIn("multi-kill", " ".join(assessment.reasons))

    def test_no_signal_is_unverified(self):
        summary = p9.EvidenceSummary(0, 0, [], [], [], 0, 0.0, [])
        structure = p9.assess_structure([], {"event_windows": []}, 0.0, 10.0)
        assessment = p9.assess_exceptional(summary, structure, {})
        self.assertEqual("unverified", assessment.classification)


class Phase9BoundaryAndDurationTests(unittest.TestCase):
    def test_setup_and_aftermath_extend_bounds_within_limit(self):
        refs = [
            event_ref("setup", 8.0, 10.0, roles=("buildup",)),
            event_ref("reaction", 18.0, 19.0, roles=("aftermath",)),
        ]
        boundaries = p9.assess_boundaries(refs, {}, 10.0, 18.0, 30.0, p9.IntelligenceConfig())
        self.assertAlmostEqual(8.0, boundaries.proposed_start)
        self.assertAlmostEqual(19.0, boundaries.proposed_end)
        self.assertEqual(2.0, boundaries.start_shift)
        self.assertEqual(1.0, boundaries.end_shift)

    def test_extension_beyond_limit_is_not_applied(self):
        refs = [event_ref("setup", 5.0, 10.0, roles=("buildup",))]
        boundaries = p9.assess_boundaries(refs, {}, 10.0, 18.0, 30.0, p9.IntelligenceConfig())
        self.assertEqual(10.0, boundaries.proposed_start)
        self.assertTrue(boundaries.retained_reasons)

    def test_proposed_bounds_never_exceed_source(self):
        refs = [event_ref("reaction", 29.0, 31.0, roles=("aftermath",))]
        boundaries = p9.assess_boundaries(refs, {}, 25.0, 29.0, 30.0, p9.IntelligenceConfig())
        self.assertEqual(30.0, boundaries.proposed_end)

    def test_requested_length_rejects_excess_context(self):
        boundaries = p9.BoundaryAssessment(8.0, 22.0, 2.0, 2.0, ["setup"], ["payoff"])
        assessment, reasons = p9.assess_duration(
            boundaries, 10.0, 20.0, 30.0, p9.IntelligenceConfig.from_mapping({"requested_length_seconds": 8.0})
        )
        self.assertFalse(assessment.within_settings)
        self.assertTrue(reasons)

    def test_original_bounds_retained_when_context_exceeds_request(self):
        boundaries = p9.BoundaryAssessment(8.0, 19.0, 2.0, 1.0, ["setup"], [])
        assessment, _ = p9.assess_duration(
            boundaries, 10.0, 18.0, 30.0, p9.IntelligenceConfig.from_mapping({"requested_length_seconds": 10.0})
        )
        self.assertTrue(assessment.within_settings)
        self.assertEqual(10.0, assessment.start)
        self.assertEqual(18.0, assessment.end)


class Phase9ScoringTests(unittest.TestCase):
    def make_assessment(self, records, refs=(), start=0.0, end=10.0, config=None):
        item = candidate("c1", start, end, records=records, refs=refs)
        return p9._assess_one(item, records, 60.0, config or p9.IntelligenceConfig())

    def test_multi_signal_candidate_scores_above_weak_candidate(self):
        strong = self.make_assessment(strong_records())
        weak = self.make_assessment([record("a", "audio", 0.0, 10.0, status="ok", measurements={"max_rms": 0.01})])
        self.assertGreater(strong.base_score, weak.base_score)

    def test_loud_audio_alone_is_not_automatic_winner(self):
        loud = self.make_assessment([
            record("a", "audio", 0.0, 10.0, status="ok", measurements={"max_rms": 1.0})
        ])
        balanced = self.make_assessment(strong_records())
        self.assertGreater(balanced.base_score, loud.base_score)

    def test_uncertainty_reduces_score(self):
        records = [record("a", "audio", 0.0, 10.0, status="degraded", measurements={"max_rms": 0.2})]
        assessment = self.make_assessment(records)
        self.assertLess(assessment.base_score, 0.6)

    def test_scores_are_bounded(self):
        assessment = self.make_assessment(strong_records())
        for value in assessment.components.values():
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)
        self.assertGreaterEqual(assessment.base_score, 0.0)
        self.assertLessEqual(assessment.base_score, 1.0)

    def test_duration_fit_uses_active_bounds(self):
        default_fit = self.make_assessment(strong_records()).components["duration_fit"]
        explicit_fit = self.make_assessment(
            strong_records(),
            config=p9.IntelligenceConfig.from_mapping({
                "requested_length_seconds": 20.0,
                "min_length_seconds": 9.0,
            }),
        ).components["duration_fit"]
        self.assertGreaterEqual(default_fit, 0.0)
        self.assertLessEqual(default_fit, 1.0)
        self.assertNotEqual(default_fit, explicit_fit)


class Phase9RankingTests(unittest.TestCase):
    def analyze(self, *items, config=None):
        return p9.analyze(result_with(*items), config=config or {"requested_length_seconds": 12.0})

    def test_global_ranking_uses_final_score_order(self):
        first = candidate("first", 1.0, 8.0, records=strong_records(0.0))
        second_records = strong_records(12.0)
        second = candidate("second", 13.0, 20.0, records=second_records, ranking_score=0.9)
        result = self.analyze(first, second)
        self.assertEqual(2, len(result.selected))
        self.assertEqual([1, 2], [item.rank for item in result.selected])
        self.assertGreaterEqual(result.selected[0].final_score, result.selected[1].final_score)

    def test_near_duplicate_is_rejected_with_diagnostic(self):
        records = strong_records()
        first = candidate("first", 1.0, 9.0, records=records)
        duplicate = candidate("duplicate", 1.2, 9.2, records=records)
        result = self.analyze(first, duplicate)
        self.assertEqual(1, len(result.selected))
        self.assertTrue(any("duplicate" in value for value in result.rejected[0].rejection_reasons))

    def test_distinct_near_events_are_preserved(self):
        first = candidate("first", 1.0, 7.0, records=strong_records(0.0))
        second = candidate("second", 9.0, 15.0, records=strong_records(7.0))
        result = self.analyze(first, second)
        self.assertEqual(2, len(result.selected))

    def test_target_count_is_respected_without_deleting_diagnostics(self):
        items = [
            candidate(f"c{index}", index * 10.0, index * 10.0 + 5.0, records=strong_records(index * 10.0))
            for index in range(4)
        ]
        result = p9.analyze(
            result_with(*items, duration=60.0),
            config={"requested_length_seconds": 8.0, "target_count": 2},
        )
        self.assertEqual(2, len(result.selected))
        self.assertEqual(2, len(result.rejected))
        self.assertTrue(any("requested candidate count" in value for value in result.rejected[0].rejection_reasons))

    def test_region_crowding_reduces_uniqueness(self):
        items = [
            candidate("c1", 1.0, 8.0, records=strong_records(0.0)),
            candidate("c2", 2.0, 9.0, records=strong_records(1.0)),
            candidate("c3", 3.0, 10.0, records=strong_records(2.0)),
        ]
        result = self.analyze(*items)
        self.assertTrue(any(item.uniqueness < 1.0 for item in result.selected))

    def test_ranking_is_deterministic(self):
        items = [
            candidate("c1", 1.0, 7.0, records=strong_records(0.0)),
            candidate("c2", 12.0, 18.0, records=strong_records(11.0)),
        ]
        first = p9.analyze(result_with(*items), config={"requested_length_seconds": 10.0}).to_dict()
        second = p9.analyze(result_with(*items), config={"requested_length_seconds": 10.0}).to_dict()
        for payload in (first, second):
            payload.pop("elapsed_seconds", None)
        self.assertEqual(first, second)


class Phase9SafetyTests(unittest.TestCase):
    def test_input_documents_are_not_mutated(self):
        item = candidate("c1", 1.0, 7.0, records=strong_records(), refs=[event_ref("e1", 1.0, 7.0)])
        snapshot = copy.deepcopy(item)
        p9.analyze(result_with(item), config={"requested_length_seconds": 10.0})
        self.assertEqual(snapshot, item)

    def test_result_is_json_serializable(self):
        item = candidate("c1", 1.0, 7.0, records=strong_records())
        result = p9.analyze(result_with(item), config={"requested_length_seconds": 10.0})
        text = json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True)
        self.assertIn("final_clipping_intelligence-v1", text)

    def test_assessment_ids_are_stable(self):
        item = candidate("c1", 1.0, 7.0, records=strong_records())
        first = p9.analyze(result_with(item), config={"requested_length_seconds": 10.0})
        second = p9.analyze(result_with(item), config={"requested_length_seconds": 10.0})
        self.assertEqual(
            first.assessments[0].assessment_id,
            second.assessments[0].assessment_id,
        )

    def test_module_has_no_app_jobs_or_postclip_coupling(self):
        import inspect
        source = inspect.getsource(p9)
        for forbidden in ("import app", "import jobs", "import reedit", "import smart", "postclip_"):
            self.assertNotIn(forbidden, source)

    def test_large_candidate_set_is_bounded(self):
        items = [
            candidate(f"c{index}", index * 20.0, index * 20.0 + 6.0, records=strong_records(index * 20.0))
            for index in range(250)
        ]
        tracemalloc.start()
        started = time.perf_counter()
        result = p9.analyze(result_with(*items, duration=6000.0), config={"requested_length_seconds": 8.0})
        elapsed = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertLess(elapsed, 8.0)
        self.assertLess(peak, 80 * 1024 * 1024)
        self.assertEqual(250, len(result.assessments))

    def test_evidence_failure_reason_is_preserved(self):
        records = [record("a", "audio", 0.0, 10.0, status="failed", measurements={"max_rms": 0.3})]
        item = candidate("c1", 1.0, 6.0, records=records)
        result = p9.analyze(result_with(item), config={"requested_length_seconds": 10.0})
        self.assertTrue(any("unusable" in value for value in result.rejected[0].rejection_reasons))

    def test_exact_canonical_hash_of_result_does_not_depend_on_elapsed_time(self):
        item = candidate("c1", 1.0, 7.0, records=strong_records())
        first = p9.analyze(result_with(item), config={"requested_length_seconds": 10.0}).to_dict()
        second = p9.analyze(result_with(item), config={"requested_length_seconds": 10.0}).to_dict()
        first.pop("elapsed_seconds")
        second.pop("elapsed_seconds")
        self.assertEqual(canonical_hash(first), canonical_hash(second))


if __name__ == "__main__":
    unittest.main()
