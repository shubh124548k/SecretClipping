import copy
import math
import unittest
from unittest.mock import patch

import boundary_refinement
import candidate_funnel
import smart
import stage_engine
from candidate_models import ClipCandidate, window_iou
from candidate_ranking import CandidateRankingResult
from context_events import ContextEvent

SOURCE = {"path": "funnel-source.mp4", "size": 100}


def make_event(index, start, end, chunk_id, *, record_id=None):
    record_id = record_id or f"record-{index}"
    event = ContextEvent(
        source_identity=dict(SOURCE),
        start=start,
        end=end,
        chunk_ids=[chunk_id],
        evidence_refs=[{"record_id": record_id, "evidence_type": "visual", "chunk_id": chunk_id, "status": "ok"}],
        observations=[
            {
                "observation_id": f"obs-{index}",
                "signal": "visual_activity",
                "record_id": record_id,
                "start": start,
                "end": end,
                "strength": 0.4,
            }
        ],
        coverage={"status": "verified", "verified_intervals": [{"start": 0.0, "end": 400.0}]},
        certainty={"level": "multi_signal", "signals": ["visual"], "reasons": []},
    )
    return event.validate()


def make_record(index, chunk_id, start, end, *, status="ok", evidence_type="visual"):
    return {
        "record_id": f"record-{index}",
        "chunk_id": chunk_id,
        "core_start": start,
        "core_end": end,
        "status": status,
        "evidence_type": evidence_type,
    }


def make_candidate(index, start, end, event, score, *, record_status="ok", chunk_id="chunk-000000", record_id=None):
    record_id = record_id or f"record-{index}"
    return ClipCandidate(
        source_identity=dict(SOURCE),
        start=start,
        end=end,
        duration=end - start,
        event_ids=[event.event_id],
        evidence_refs=[
            {
                "record_id": record_id,
                "evidence_type": "visual",
                "chunk_id": chunk_id,
                "status": record_status,
            }
        ],
        ranking={"score": score, "rank": index + 1},
        quality={"score": score},
        discovery={"basis": "core"},
        status="ranked",
    ).validate()


def make_dataset(count=80, *, clip_length=20.0):
    records = []
    events = []
    candidates = []
    for index in range(count):
        start = 4.0 + (index * 388.0 / max(1, count - 1))
        end = min(400.0, start + 8.0)
        chunk_index = min(3, int(start // 100.0))
        chunk_id = f"chunk-{chunk_index:06d}"
        record_id = f"record-{index}"
        event = make_event(index, start, end, chunk_id, record_id=record_id)
        records.append(
            make_record(
                index,
                chunk_id,
                chunk_index * 100.0,
                (chunk_index + 1) * 100.0,
            )
        )
        events.append(event)
        candidates.append(
            make_candidate(
                index,
                start,
                end,
                event,
                0.2 + 0.007 * index,
                chunk_id=chunk_id,
                record_id=record_id,
            )
        )
    ranked = CandidateRankingResult(
        candidates=candidates,
        parameters={"preferred_min_seconds": 8.0, "preferred_max_seconds": clip_length},
        evaluated_count=len(candidates),
    )
    return ranked, events, records


def make_funnel(events, records, *, clip_length=20.0, target_count=3, config=None):
    return candidate_funnel.CandidateFunnel(
        events=events,
        evidence_records=records,
        transcript_words=None,
        source_duration=400.0,
        clip_length=clip_length,
        target_count=target_count,
        config=config,
    )


class FunnelCoverageConsolidationTests(unittest.TestCase):
    def test_full_timeline_coverage_is_audited_without_skipping_candidates(self):
        ranked, events, records = make_dataset()
        funnel = make_funnel(events, records)
        prepared = funnel.prepare(ranked)

        stage_a = prepared.report["stages"]["A"]
        stage_b = prepared.report["stages"]["B"]
        self.assertEqual(stage_a["region_count"], 4)
        self.assertEqual(stage_a["candidate_count"], 80)
        self.assertTrue(all(value > 0 for value in stage_a["candidate_counts_by_region"].values()))
        self.assertFalse(stage_a["skipped_candidates"])
        self.assertEqual(stage_b["input_candidates"], 80)
        self.assertEqual(stage_b["accounted_candidates"], 80)
        self.assertEqual(stage_b["consolidated_candidates"], 80 - stage_b["neighborhoods"])
        self.assertLess(stage_b["neighborhoods"], 80)
        self.assertGreater(stage_b["neighborhoods"], 0)

    def test_consolidation_keeps_best_scored_representative_and_is_deterministic(self):
        group_events = []
        group_records = []
        group_candidates = []
        for index, score in enumerate((0.1, 0.4, 0.2, 0.5, 0.3)):
            event = make_event(index, 10.0, 18.0, "chunk-000000", record_id=f"group-record-{index}")
            group_events.append(event)
            group_record = make_record(index, "chunk-000000", 0.0, 100.0)
            group_record["record_id"] = f"group-record-{index}"
            group_records.append(group_record)
            group_candidates.append(
                make_candidate(
                    index + 100,
                    10.0,
                    18.0,
                    event,
                    score,
                    chunk_id="chunk-000000",
                    record_id=f"group-record-{index}",
                )
            )
        ranked = CandidateRankingResult(
            candidates=group_candidates,
            parameters={"preferred_min_seconds": 8.0, "preferred_max_seconds": 20.0},
            evaluated_count=len(group_candidates),
        )
        original = copy.deepcopy(ranked.candidates)
        first = make_funnel(group_events, group_records).prepare(ranked)
        second = make_funnel(group_events, group_records).prepare(ranked)

        self.assertEqual(first.report["stages"]["B"]["neighborhoods"], 1)
        self.assertEqual(
            [item.candidate_id for item in first.candidates],
            [item.candidate_id for item in second.candidates],
        )
        self.assertEqual(first.candidates[0].ranking["score"], 0.5)
        self.assertEqual(ranked.candidates, original)

    def test_neighborhood_width_is_derived_from_clip_length_not_a_quota(self):
        ranked, events, records = make_dataset()
        short = make_funnel(events, records, clip_length=20.0).prepare(ranked)
        long = make_funnel(events, records, clip_length=80.0).prepare(ranked)
        self.assertEqual(short.report["stages"]["B"]["spacing_seconds"], 10.0)
        self.assertEqual(long.report["stages"]["B"]["spacing_seconds"], 40.0)
        self.assertLess(
            long.report["stages"]["B"]["neighborhoods"],
            short.report["stages"]["B"]["neighborhoods"],
        )
        self.assertIsNone(short.report["config"]["candidate_quota"])
        upper_bound = math.ceil(400.0 / 10.0) + 4
        self.assertLessEqual(short.report["stages"]["B"]["neighborhoods"], upper_bound)


class FunnelVerificationSelectionTests(unittest.TestCase):
    def test_context_verification_keeps_supported_windows_and_accounts_for_deferred(self):
        events = []
        records = []
        candidates = []
        for index, start in enumerate((10.0, 120.0)):
            record_id = f"verify-record-{index}"
            event = make_event(index + 200, start, start + 8.0, "chunk-000001", record_id=record_id)
            record = make_record(index + 200, "chunk-000001", 0.0, 200.0)
            record["record_id"] = record_id
            if index == 1:
                record["status"] = "failed"
            events.append(event)
            records.append(record)
            candidates.append(
                make_candidate(
                    index + 200,
                    start,
                    start + 8.0,
                    event,
                    0.8 - 0.1 * index,
                    record_status="ok" if index == 0 else "failed",
                    chunk_id="chunk-000001",
                    record_id=record_id,
                )
            )
        ranked = CandidateRankingResult(
            candidates=candidates,
            parameters={"preferred_min_seconds": 8.0, "preferred_max_seconds": 20.0},
            evaluated_count=len(candidates),
        )

        prepared = make_funnel(events, records).prepare(ranked)
        stage_d = prepared.report["stages"]["D"]
        self.assertEqual(
            stage_d["input_candidates"],
            stage_d["accepted_candidates"] + sum(stage_d["deferred_by_reason"].values()),
        )
        self.assertEqual(stage_d["status_counts"].get("verified", 0), 1)
        self.assertEqual(stage_d["deferred_by_reason"].get("unsupported", 0), 1)
        self.assertEqual(stage_d["regions_with_accepted_candidates"], 1)
        for candidate in prepared.candidates:
            info = candidate.relationships["funnel"]["deep_verification"]
            self.assertIn(info["status"], {"verified", "uncertain"})
            self.assertGreater(info["event_count"], 0)

    def test_timed_transcript_words_keep_a_window_without_measured_evidence(self):
        record_id = "transcript-record"
        event = make_event(300, 10.0, 18.0, "chunk-000000", record_id=record_id)
        record = make_record(300, "chunk-000000", 0.0, 100.0, status="failed")
        record["record_id"] = record_id
        candidates = [
            make_candidate(
                300, 10.0, 18.0, event, 0.8,
                record_status="failed", chunk_id="chunk-000000", record_id=record_id,
            )
        ]
        ranked = CandidateRankingResult(
            candidates=candidates,
            parameters={"preferred_min_seconds": 8.0, "preferred_max_seconds": 20.0},
            evaluated_count=len(candidates),
        )
        words = [
            {"start": 10.0 + index, "end": 10.5 + index, "text": text}
            for index, text in enumerate(("bhai", "dekho", "galti", "yaar"))
        ]
        funnel = candidate_funnel.CandidateFunnel(
            events=[event], evidence_records=[record], transcript_words=words,
            source_duration=400.0, clip_length=20.0, target_count=1,
        )
        prepared = funnel.prepare(ranked)
        self.assertEqual(len(prepared.candidates), 1)
        info = prepared.candidates[0].relationships["funnel"]["deep_verification"]
        self.assertEqual(info["status"], "uncertain")
        self.assertEqual(info["positive_record_count"], 0)
        self.assertEqual(info["transcript_word_count"], 4)

    def test_global_final_selection_is_overlap_aware_and_preserves_regions(self):
        ranked, events, records = make_dataset()
        funnel = make_funnel(events, records)
        prepared = funnel.prepare(ranked)
        refined = boundary_refinement.refine_ranked_result(
            prepared.candidates,
            events=events,
            evidence_records=records,
            source_duration=400.0,
        )
        final = funnel.finalize(refined)

        stage_f = final.report["stages"]["F"]
        self.assertEqual(stage_f["refined_candidates"], len(prepared.candidates))
        self.assertLess(stage_f["refined_candidates"], len(ranked.candidates))
        self.assertEqual(stage_f["selected_candidates"], len(final.refinement.candidates))
        self.assertIsNone(stage_f["candidate_quota"])
        self.assertEqual(stage_f["regions_without_final_candidates"], [])
        for left_index, left in enumerate(final.refinement.candidates):
            for right in final.refinement.candidates[left_index + 1:]:
                overlap = window_iou(left.start, left.end, right.start, right.end)
                self.assertLessEqual(overlap, stage_f["selection_overlap"] + 1e-6)

    def test_final_selection_has_no_forced_count_and_is_repeatable(self):
        ranked, events, records = make_dataset(count=40)
        results = []
        for _ in range(2):
            funnel = make_funnel(events, records, target_count=1)
            prepared = funnel.prepare(ranked)
            refined = boundary_refinement.refine_ranked_result(
                prepared.candidates,
                events=events,
                evidence_records=records,
                source_duration=400.0,
            )
            final = funnel.finalize(refined)
            results.append([item.candidate_id for item in final.refinement.candidates])
        self.assertEqual(results[0], results[1])
        self.assertGreater(len(results[0]), 1)
        self.assertLessEqual(len(results[0]), len(ranked.candidates))


class ProductionWiringTests(unittest.TestCase):
    def test_find_passes_real_target_count_without_changing_its_signature(self):
        result = stage_engine.PipelineResult(
            candidates=[stage_engine.StageCandidate(start=0.0, end=8.0, ranking_score=0.5)],
            report={},
            complete=True,
        )
        with patch.object(stage_engine, "run_pipeline", return_value=result) as run, patch.object(
            smart, "_stage_find", return_value=([], "stubbed")
        ), patch.object(smart, "_legacy_find", return_value=([], "legacy")):
            clips, engine = smart.find("source.mp4", 400.0, 4, 20.0, lambda *_: None)
        self.assertEqual(clips, [])
        self.assertEqual(engine, "legacy | stage candidates filtered; legacy fallback")
        self.assertEqual(run.call_args.kwargs["target_count"], 4)

    def test_stage_candidates_filtered_to_zero_retain_legacy_clips(self):
        result = stage_engine.PipelineResult(
            candidates=[stage_engine.StageCandidate(start=0.0, end=8.0, ranking_score=0.5)],
            report={"diagnostics": ["transcript filter"]},
            complete=True,
        )
        legacy_clips = [{"start": 0.0, "end": 8.0, "score": 42}]
        with patch.object(stage_engine, "run_pipeline", return_value=result), patch.object(
            smart, "_stage_find", return_value=([], "stubbed")
        ), patch.object(smart, "_legacy_find", return_value=(legacy_clips, "legacy")):
            clips, engine = smart.find("source.mp4", 400.0, 4, 20.0, lambda *_: None)
        self.assertEqual(clips, legacy_clips)
        self.assertIn("legacy fallback", engine)
        self.assertTrue(any(
            "Stage candidates filtered to zero" in item
            for item in clips[0]["stage_report"]["diagnostics"]
        ))

    def test_stage_engine_has_additive_target_count_parameter(self):
        self.assertIn("target_count", stage_engine.run_pipeline.__code__.co_varnames)
        self.assertIn("target_count", stage_engine.run_pipeline.__annotations__)

    def test_funnel_config_can_be_explicitly_disabled(self):
        enabled = candidate_funnel.FunnelConfig.from_mapping(None, clip_length=20.0)
        disabled = candidate_funnel.FunnelConfig.from_mapping({"enabled": False}, clip_length=20.0)
        self.assertTrue(enabled.enabled)
        self.assertFalse(disabled.enabled)


if __name__ == "__main__":
    unittest.main()
