import copy
import json
import time
import unittest
from collections.abc import Mapping

import boundary_refinement as br
import candidate_models as cm
import candidate_ranking as cr
import context_events as ce
import evidence as ev
from timeline_checkpoint import canonical_hash

SOURCE = {"path": "sample.mp4", "size": 10}
FORBIDDEN_KEYS = {"viral", "viral_score", "viral_probability", "semantic_label", "clip_selection", "selected"}


def region(start, end, status, signals=(), refs=()):
    """Build one Stage 4 structure region."""
    return {
        "start": round(float(start), 6),
        "end": round(float(end), 6),
        "status": status,
        "reason": "test region",
        "signals": list(signals),
        "evidence_refs": list(refs),
    }


def observation(
    obs_id,
    signal,
    start,
    end,
    record_id,
    evidence_type="audio",
    record_status="ok",
    strength=0.5,
):
    """Build one Stage 4 observation document."""
    return {
        "observation_id": obs_id,
        "signal": signal,
        "start": round(float(start), 6),
        "end": round(float(end), 6),
        "chunk_id": "c0",
        "chunk_index": 0,
        "evidence_type": evidence_type,
        "record_id": record_id,
        "record_status": record_status,
        "strength": strength,
        "details": {"basis": "test"},
    }


def make_event(
    start,
    end,
    *,
    core_start,
    core_end,
    prefix="e",
    chunk_ids=("c0",),
    records=(("r-audio", "audio"),),
    signals=("audio_peak",),
    buildup=None,
    aftermath=None,
    extra_observations=(),
    coverage=None,
    status="constructed",
    source=None,
    parameters=None,
):
    """Build a valid Stage 4 continuity event for boundary refinement tests."""
    refs = [
        {
            "record_id": record_id,
            "evidence_type": evidence_type,
            "chunk_id": chunk_ids[0],
            "status": "ok",
            "positive": True,
        }
        for record_id, evidence_type in records
    ]
    observations = []
    for index, signal in enumerate(signals):
        evidence_type = "visual" if signal.startswith("visual") else "audio"
        record_id = next(
            (item[0] for item in records if item[1] == evidence_type),
            records[0][0],
        )
        value = 30.0 if evidence_type == "visual" else 0.5
        observations.append(
            observation(
                f"{prefix}-signal-{index}",
                signal,
                core_start,
                core_end,
                record_id,
                evidence_type,
                "ok",
                value,
            )
        )
    if not signals:
        observations.append(
            observation(
                f"{prefix}-failed",
                "audio_activity",
                core_start,
                core_end,
                records[0][0],
                records[0][1],
                "failed",
                None,
            )
        )
    observations.extend(extra_observations)
    default_coverage = {
        "status": "verified",
        "source": "session",
        "verified_intervals": [{"start": 0.0, "end": 60.0}],
        "gaps": [],
        "failed_chunks": [],
        "missing_chunks": [],
        "chunk_statuses": {chunk_id: "completed" for chunk_id in chunk_ids},
    }
    core_status = "supported" if signals else "uncertain"
    structure = {
        "buildup": buildup or region(start, core_start, "unavailable"),
        "core": region(core_start, core_end, core_status, signals, [item[0] for item in records]),
        "aftermath": aftermath or region(core_end, end, "unavailable"),
        "classification": "temporal_position_only",
    }
    return ce.ContextEvent(
        source_identity=dict(source or SOURCE),
        start=start,
        end=end,
        chunk_ids=list(chunk_ids),
        evidence_refs=refs,
        observations=observations,
        continuity={"cross_chunk": len(chunk_ids) > 1, "chunk_order": list(chunk_ids)},
        structure=structure,
        coverage=dict(coverage or default_coverage),
        certainty={"level": "single_signal", "signals": ["audio"]},
        diagnostics=[],
        parameters=dict(parameters or {"context_seconds": 1.0}),
        status=status,
    ).validate()


def make_candidate(
    start,
    end,
    *,
    events=(),
    event_ids=None,
    tag="c",
    records=(("r-audio", "audio"),),
    source=None,
    ranking=None,
    parameters=None,
    status="ranked",
):
    """Build a valid Stage 5 candidate for boundary refinement tests."""
    ids = list(event_ids) if event_ids is not None else [event.event_id for event in events]
    refs = [
        {
            "record_id": record_id,
            "evidence_type": evidence_type,
            "chunk_id": "c0",
            "status": "ok",
            "positive": True,
        }
        for record_id, evidence_type in records
    ]
    return cm.ClipCandidate(
        source_identity=dict(source or SOURCE),
        status=status,
        start=start,
        end=end,
        duration=round(end - start, 6),
        event_ids=ids or ["missing-event"],
        evidence_refs=refs,
        relationships={"basis": "stage4_event_continuity"},
        discovery={"basis": "core", "tag": tag},
        certainty={"level": "single_signal"},
        ranking=dict(ranking or {"score": 0.5, "rank": 1}),
        validation={"status": "valid"},
        parameters=dict(parameters or {"context_seconds": 1.0, "tag": tag}),
    ).validate()


def make_record(
    record_id,
    evidence_type,
    *,
    start=0.0,
    end=60.0,
    chunk_id="c0",
    status="ok",
    measurements=None,
    parameters=None,
):
    """Build a valid Stage 3 evidence record."""
    return ev.EvidenceRecord(
        evidence_type=evidence_type,
        source_identity=dict(SOURCE),
        chunk_id=chunk_id,
        chunk_index=0,
        start=start,
        end=end,
        core_start=start,
        core_end=end,
        parameters=dict(parameters or {}),
        status=status,
        measurements=dict(measurements or {}),
    ).validate()


def refs_from(*records):
    """Return evidence-reference pairs using real Stage 3 record identities."""
    return tuple((record.record_id, record.evidence_type) for record in records)


def refine(*candidates, events=(), records=(), source_duration=60.0, **kwargs):
    """Run Stage 6 refinement with explicit Stage 2-5 inputs."""
    return br.refine_boundaries(
        list(candidates),
        events=list(events),
        evidence_records=list(records),
        source_duration=source_duration,
        **kwargs,
    )


def adjustment(record, side):
    """Return the named boundary adjustment."""
    return next(item for item in record.boundary_adjustments if item.side == side)


def has_forbidden_key(value):
    """Report whether a serialized result contains a forbidden decision key."""
    if isinstance(value, Mapping):
        if any(str(key).lower() in FORBIDDEN_KEYS for key in value):
            return True
        return any(has_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(has_forbidden_key(item) for item in value)
    return False


class RefinementConfigTests(unittest.TestCase):
    def test_config_defaults_and_serialization(self):
        config = br.RefinementConfig.from_mapping(None)
        self.assertEqual(config.max_shift_before_seconds, 2.0)
        self.assertEqual(config.max_shift_after_seconds, 2.0)
        self.assertEqual(config.min_shift_seconds, 0.05)
        self.assertIsNone(config.preferred_min_seconds)
        self.assertIsNone(config.preferred_max_seconds)
        document = config.to_dict()
        self.assertEqual(br.RefinementConfig.from_mapping(document).to_dict(), document)

    def test_config_validation_rejects_unsafe_values(self):
        invalid = [
            {"max_shift_before_seconds": -1.0},
            {"max_shift_after_seconds": -0.1},
            {"min_shift_seconds": -0.01},
            {"visual_active_diff": 0.0},
            {"audio_quiet_rms": -0.1},
            {"min_support_signals": 0},
            {"preferred_min_seconds": 10.0, "preferred_max_seconds": 1.0},
            {"preferred_min_seconds": float("nan")},
        ]
        for item in invalid:
            with self.subTest(item=item), self.assertRaises(ValueError):
                br.RefinementConfig.from_mapping(item)


class BoundaryRefinementTests(unittest.TestCase):
    def test_start_and_end_are_refined_with_context(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), ("r-audio",)),
            aftermath=region(12.0, 13.0, "supported", ("audio_activity",), ("r-audio",)),
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        self.assertEqual(result.evaluated_count, 1)
        self.assertEqual(result.changed_count, 1)
        self.assertEqual(len(result.candidates), 1)
        record = result.candidates[0]
        self.assertEqual((record.original_start, record.original_end), (10.0, 12.0))
        self.assertEqual((record.start, record.end, record.duration), (9.5, 13.0, 3.5))
        self.assertEqual(adjustment(record, "start").status, "applied")
        self.assertEqual(adjustment(record, "end").status, "applied")
        self.assertIn("buildup", adjustment(record, "start").reason)
        self.assertIn("aftermath", adjustment(record, "end").reason)
        self.assertEqual(record.validation["status"], "valid")
        self.assertEqual(record.confidence["level"], "high")

    def test_no_refinement_when_supporting_event_is_absent(self):
        candidate = make_candidate(10.0, 12.0, event_ids=["missing-event"])
        result = refine(candidate)

        self.assertEqual(result.unchanged_count, 1)
        record = result.candidates[0]
        self.assertEqual((record.start, record.end), (10.0, 12.0))
        self.assertTrue(all(item.status == "retained" for item in record.boundary_adjustments))
        self.assertEqual(record.confidence["level"], "none")
        self.assertIn("incomplete", (record.validation["status"], "incomplete"))
        self.assertTrue(any("referenced event" in item for item in result.diagnostics))

    def test_audio_pause_supports_start_and_end(self):
        record = make_record(
            "r-audio",
            "audio",
            measurements={
                "windows": [
                    {"start": 9.9, "end": 10.0, "rms": 0.001, "peak": 0.01},
                    {"start": 14.0, "end": 14.1, "rms": 0.001, "peak": 0.01},
                ]
            },
            parameters={"quiet_threshold": 0.015},
        )
        refs = refs_from(record)
        event = make_event(10.0, 14.0, core_start=10.1, core_end=13.9, records=refs)
        candidate = make_candidate(10.2, 13.9, events=[event], records=refs)
        result = refine(candidate, events=[event], records=[record])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (10.0, 14.0))
        self.assertIn("audio pause", adjustment(refined, "start").reason)
        self.assertIn("audio pause", adjustment(refined, "end").reason)
        self.assertIn("audio_activity", refined.confidence["signals"])
        self.assertEqual(
            {frozenset(item["roles"]) for item in refined.supporting_evidence_refs},
            {frozenset({"start", "end"})},
        )

    def test_visual_transitions_support_mixed_evidence(self):
        audio = make_record("r-audio", "audio", measurements={"windows": []})
        visual = make_record(
            "r-visual",
            "visual",
            measurements={
                "sampled_frames": [
                    {"start": 9.9, "end": 9.95, "mean_abs_diff": 12.0},
                    {"start": 12.05, "end": 12.1, "mean_abs_diff": 15.0},
                ]
            },
            parameters={"active_threshold": 2.0},
        )
        refs = refs_from(audio, visual)
        event = make_event(
            10.0,
            12.0,
            core_start=10.0,
            core_end=12.0,
            records=refs,
            signals=("audio_peak", "visual_scene_change"),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        result = refine(candidate, events=[event], records=[audio, visual])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (9.9, 12.1))
        self.assertIn("visual transition", adjustment(refined, "start").reason)
        self.assertIn("visual transition", adjustment(refined, "end").reason)
        self.assertIn("visual_change", refined.confidence["signals"])
        types = {item["evidence_type"] for item in refined.supporting_evidence_refs}
        self.assertEqual(types, {"audio", "visual"})

    def test_corroborated_uncertain_buildup_and_aftermath_are_preserved(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "uncertain", ("audio_activity",), ("r-audio",)),
            aftermath=region(12.0, 13.0, "uncertain", ("audio_activity",), ("r-audio",)),
            extra_observations=(
                observation("e-lead", "audio_activity", 9.6, 9.9, "r-audio", "audio", "ok", 0.1),
                observation("e-tail", "audio_activity", 12.1, 12.9, "r-audio", "audio", "ok", 0.1),
            ),
            signals=(),
            status="uncertain",
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (9.5, 13.0))
        self.assertTrue(
            any(
                token in adjustment(refined, "start").reason
                for token in ("uncertain buildup", "uncertain contextual event", "contextual event beginning")
            )
        )
        self.assertTrue(
            any(
                token in adjustment(refined, "end").reason
                for token in ("uncertain aftermath", "contextual event completion")
            )
        )
        self.assertNotEqual(refined.confidence["level"], "high")
        self.assertTrue(refined.uncertainty["reasons"])

    def test_weak_evidence_preserves_boundaries(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            signals=(),
            status="uncertain",
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (10.0, 12.0))
        self.assertTrue(all(item.status == "retained" for item in refined.boundary_adjustments))
        self.assertEqual(refined.confidence["level"], "none")

    def test_min_support_signals_blocks_weak_extension(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "uncertain", ("audio_activity",), ("r-audio",)),
            extra_observations=(
                observation("e-lead", "audio_activity", 9.6, 9.9, "r-audio", "audio", "ok", 0.1),
            ),
            signals=(),
            status="uncertain",
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event], config={"min_support_signals": 2})

        refined = result.candidates[0]
        self.assertEqual(refined.start, 10.0)
        self.assertEqual(adjustment(refined, "start").status, "retained")
        self.assertTrue(any("corroborating signal" in item for item in result.diagnostics))

    def test_incomplete_event_status_preserves_boundaries(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), ("r-audio",)),
            aftermath=region(12.0, 13.0, "supported", ("audio_activity",), ("r-audio",)),
            status="incomplete",
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (10.0, 12.0))
        self.assertTrue(all(item.status == "retained" for item in refined.boundary_adjustments))

    def test_coverage_gaps_are_not_treated_as_inactivity(self):
        coverage = {
            "status": "incomplete",
            "source": "session",
            "verified_intervals": [{"start": 0.0, "end": 60.0}],
            "gaps": [{"start": 9.7, "end": 9.8}, {"start": 12.2, "end": 12.3}],
            "failed_chunks": [],
            "missing_chunks": [],
        }
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), ("r-audio",)),
            aftermath=region(12.0, 13.0, "supported", ("audio_activity",), ("r-audio",)),
            coverage=coverage,
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (10.0, 12.0))
        self.assertEqual(refined.coverage["status"], "incomplete")
        self.assertEqual(refined.validation["status"], "incomplete")
        self.assertTrue(any("gaps" in item for item in refined.uncertainty["reasons"]))
        self.assertTrue(any("not inactivity" in item for item in result.diagnostics))

    def test_failed_intervals_preserve_boundaries(self):
        coverage = {
            "status": "incomplete",
            "source": "session",
            "verified_intervals": [{"start": 0.0, "end": 60.0}],
            "gaps": [],
            "failed_chunks": ["c1"],
            "missing_chunks": ["c2"],
        }
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            chunk_ids=("c0", "c1"),
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), ("r-audio",)),
            aftermath=region(12.0, 13.0, "supported", ("audio_activity",), ("r-audio",)),
            coverage=coverage,
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (10.0, 12.0))
        self.assertEqual(refined.coverage["failed_chunks"], ["c1"])
        self.assertEqual(refined.coverage["missing_chunks"], ["c2"])
        self.assertEqual(refined.validation["status"], "incomplete")

    def test_cross_chunk_overlap_supports_continuity(self):
        coverage = {
            "status": "verified",
            "source": "session",
            "verified_intervals": [{"start": 0.0, "end": 10.2}, {"start": 10.0, "end": 60.0}],
            "gaps": [],
            "failed_chunks": [],
            "missing_chunks": [],
        }
        event = make_event(
            9.8,
            12.2,
            core_start=10.0,
            core_end=12.0,
            chunk_ids=("c0", "c1"),
            coverage=coverage,
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (9.8, 12.2))
        self.assertEqual(refined.contextual_event_refs[0]["chunk_ids"], ["c0", "c1"])
        self.assertTrue(refined.validation["checks"])

    def test_timeline_edges_are_respected(self):
        early_event = make_event(-0.2, 2.0, core_start=0.0, core_end=1.8, prefix="early")
        early_candidate = make_candidate(0.2, 1.8, events=[early_event], tag="early")
        late_event = make_event(57.8, 60.2, core_start=58.0, core_end=60.0, prefix="late")
        late_candidate = make_candidate(58.0, 59.8, events=[late_event], tag="late")
        result = refine(early_candidate, late_candidate, events=[early_event, late_event], source_duration=60.0)

        by_id = {item.candidate_id: item for item in result.candidates}
        early = by_id[early_candidate.candidate_id]
        late = by_id[late_candidate.candidate_id]
        self.assertEqual(early.start, 0.0)
        self.assertEqual(early.end, 2.0)
        self.assertEqual(late.start, 57.8)
        self.assertEqual(late.end, 60.0)
        self.assertTrue(all(item.validation["status"] == "valid" for item in result.candidates))

    def test_very_short_and_very_long_candidates_are_handled(self):
        short_event = make_event(9.5, 10.5, core_start=10.0, core_end=10.06, prefix="short")
        short = make_candidate(10.0, 10.06, events=[short_event], tag="short")
        coverage = {
            "status": "verified",
            "source": "session",
            "verified_intervals": [{"start": 0.0, "end": 1000.0}],
            "gaps": [],
            "failed_chunks": [],
            "missing_chunks": [],
        }
        long_event = make_event(
            0.0,
            1000.0,
            core_start=10.0,
            core_end=990.0,
            prefix="long",
            coverage=coverage,
        )
        long_candidate = make_candidate(
            0.0,
            1000.0,
            events=[long_event],
            tag="long",
            ranking={"score": 0.1, "rank": 2},
        )
        result = refine(
            short,
            long_candidate,
            events=[short_event, long_event],
            source_duration=1000.0,
            config={"preferred_max_seconds": 30.0},
        )

        by_id = {item.candidate_id: item for item in result.candidates}
        short_refined = by_id[short.candidate_id]
        long_refined = by_id[long_candidate.candidate_id]
        self.assertLess(short_refined.start, short_refined.end)
        self.assertEqual(short_refined.original_duration, 0.06)
        self.assertEqual((long_refined.start, long_refined.end), (0.0, 1000.0))
        self.assertEqual(long_refined.duration_info["status"], "longer_than_preferred")
        self.assertIn("silently truncating", " ".join(long_refined.duration_info["reasons"]))

    def test_precision_and_minimum_shift_tolerance(self):
        event = make_event(
            9.950001,
            12.049999,
            core_start=10.0,
            core_end=12.0,
            parameters={"context_seconds": 1.0},
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])

        refined = result.candidates[0]
        self.assertEqual((refined.start, refined.end), (10.0, 12.0))
        self.assertEqual(refined.start, round(refined.start, 6))
        self.assertEqual(refined.end, round(refined.end, 6))

        clear_event = make_event(
            9.949999,
            12.050001,
            core_start=10.0,
            core_end=12.0,
            prefix="clear",
            parameters={"context_seconds": 2.0},
        )
        clear_candidate = make_candidate(10.0, 12.0, events=[clear_event], tag="clear")
        clear_result = refine(clear_candidate, events=[clear_event])
        self.assertEqual(
            (clear_result.candidates[0].start, clear_result.candidates[0].end),
            (9.949999, 12.050001),
        )


class DurationAndRankingTests(unittest.TestCase):
    def test_duration_preferences_are_inherited_from_ranking_parameters(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), ("r-audio",)),
            aftermath=region(12.0, 13.0, "supported", ("audio_activity",), ("r-audio",)),
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        ranked = cr.CandidateRankingResult(
            candidates=[candidate],
            parameters={"preferred_min_seconds": 5.0, "preferred_max_seconds": 6.0},
        )
        result = br.refine_ranked_result(ranked, events=[event], source_duration=60.0)

        ref = result.candidates[0]
        self.assertEqual(result.parameters["preferred_min_seconds"], 5.0)
        self.assertEqual(result.parameters["preferred_max_seconds"], 6.0)
        self.assertEqual(ref.duration, 3.5)
        self.assertEqual(ref.duration_info["status"], "shorter_than_preferred")
        self.assertTrue(any("below preferred minimum" in item for item in ref.duration_info["reasons"]))
        self.assertTrue(any("silently truncating" in item for item in ref.duration_info["reasons"]))
        self.assertTrue(any("ranking parameters" in item for item in result.diagnostics))

    def test_weak_duration_conflict_preserves_boundary_and_explains_it(self):
        event = make_event(
            10.0,
            13.0,
            core_start=10.0,
            core_end=12.0,
            aftermath=region(12.0, 13.0, "uncertain", ("audio_activity",), ("r-audio",)),
            extra_observations=(
                observation("e-tail", "audio_activity", 12.1, 12.9, "r-audio", "audio", "ok", 0.1),
            ),
            signals=(),
            status="uncertain",
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(
            candidate,
            events=[event],
            config={"preferred_max_seconds": 2.0},
        )

        ref = result.candidates[0]
        self.assertEqual(ref.end, 12.0)
        self.assertEqual(adjustment(ref, "end").status, "retained")
        self.assertTrue(any("worsen duration preference" in item for item in result.diagnostics))


class RefinementRobustnessTests(unittest.TestCase):
    def test_invalid_inputs_are_reported_or_rejected(self):
        with self.assertRaises(ValueError):
            br.refine_boundaries(object())
        candidate = make_candidate(10.0, 12.0, event_ids=["missing-event"])
        result = refine(candidate, events=[{"bad": "event"}], records=[{"bad": "record"}])
        self.assertTrue(any("ignored invalid event" in item for item in result.diagnostics))
        self.assertTrue(any("ignored invalid evidence record" in item for item in result.diagnostics))
        mismatched = refine(candidate, source_identity={"path": "other.mp4", "size": 10})
        self.assertEqual(mismatched.candidates, [])
        self.assertTrue(any("different source" in item for item in mismatched.diagnostics))

    def test_original_records_are_never_mutated(self):
        record = make_record("r-audio", "audio", measurements={"windows": []})
        refs = refs_from(record)
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            records=refs,
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), refs[0][0]),
            aftermath=region(12.0, 13.0, "supported", ("audio_activity",), refs[0][0]),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        before_candidate = copy.deepcopy(candidate.to_dict())
        before_event = copy.deepcopy(event.to_dict())
        before_record = copy.deepcopy(record.to_dict())

        result = refine(candidate, events=[event], records=[record])

        self.assertEqual(candidate.to_dict(), before_candidate)
        self.assertEqual(event.to_dict(), before_event)
        self.assertEqual(record.to_dict(), before_record)
        self.assertEqual(result.candidates[0].original_candidate, before_candidate)
        self.assertEqual(
            (result.candidates[0].original_start, result.candidates[0].original_end),
            (10.0, 12.0),
        )

    def test_provenance_is_preserved_without_forbidden_keys(self):
        event = make_event(9.5, 13.0, core_start=10.0, core_end=12.0)
        candidate = make_candidate(
            10.0,
            12.0,
            events=[event],
            ranking={"score": 0.75, "rank": 3},
        )
        result = refine(candidate, events=[event])
        ref = result.candidates[0]

        self.assertEqual(ref.candidate_id, candidate.candidate_id)
        self.assertEqual(ref.source_identity, SOURCE)
        self.assertEqual(ref.provenance["candidate_event_ids"], [event.event_id])
        self.assertEqual(ref.provenance["candidate_evidence_record_ids"], ["r-audio"])
        self.assertEqual(ref.provenance["ranking_score"], 0.75)
        self.assertEqual(ref.provenance["ranking_rank"], 3)
        self.assertEqual(ref.contextual_event_refs[0]["event_id"], event.event_id)
        document = result.to_dict()
        json.dumps(document, sort_keys=True)
        self.assertFalse(has_forbidden_key(document))

    def test_serialization_round_trip_and_validation(self):
        event = make_event(
            9.5,
            13.0,
            core_start=10.0,
            core_end=12.0,
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), ("r-audio",)),
        )
        candidate = make_candidate(10.0, 12.0, events=[event])
        result = refine(candidate, events=[event])
        original = result.candidates[0]

        restored = br.RefinedCandidate.from_dict(original.to_dict())
        self.assertEqual(restored.to_dict(), original.to_dict())
        self.assertEqual(br.refinement_documents([original.to_dict()])[0][0].to_dict(), original.to_dict())
        self.assertEqual(len(br.refinement_documents([object()])[1]), 1)
        canonical_hash(result.to_dict())

        tampered = original.to_dict()
        tampered["start"] = tampered["end"]
        with self.assertRaises(ValueError):
            br.RefinedCandidate.from_dict(tampered)
        bad_id = original.to_dict()
        bad_id["refinement_id"] = "bad-id"
        with self.assertRaises(ValueError):
            br.RefinedCandidate.from_dict(bad_id)

    def test_result_counts_are_consistent(self):
        event = make_event(9.5, 13.0, core_start=10.0, core_end=12.0, prefix="a")
        changed = make_candidate(10.0, 12.0, events=[event], tag="a")
        unchanged_event = make_event(10.0, 12.0, core_start=10.0, core_end=12.0, prefix="b")
        unchanged = make_candidate(10.0, 12.0, events=[unchanged_event], tag="b")
        result = refine(changed, unchanged, events=[event, unchanged_event])

        self.assertEqual(result.evaluated_count, 2)
        self.assertEqual(result.changed_count + result.unchanged_count, len(result.candidates))
        self.assertEqual(result.changed_count, 1)
        self.assertFalse(result.cancelled)
        self.assertEqual(result.parameters["method"] if "method" in result.parameters else result.candidates[0].method, br.REFINEMENT_METHOD)

    def test_determinism_is_independent_of_input_order(self):
        events = []
        candidates = []
        records = []
        for index, start in enumerate((5.0, 15.0, 25.0)):
            event = make_event(
                start - 0.5,
                start + 2.5,
                core_start=start,
                core_end=start + 2.0,
                prefix=f"e{index}",
            )
            record = make_record(f"r-{index}", "audio", measurements={"windows": []})
            candidate = make_candidate(
                start,
                start + 2.0,
                events=[event],
                records=((f"r-{index}", "audio"),),
                tag=f"c{index}",
                ranking={"score": 0.1 * index, "rank": index + 1},
            )
            events.append(event)
            records.append(record)
            candidates.append(candidate)

        first = refine(*candidates, events=events, records=records).to_dict()
        second = refine(
            *list(reversed(candidates)),
            events=list(reversed(events)),
            records=list(reversed(records)),
        ).to_dict()
        self.assertEqual(first, second)

    def test_large_workload_completes_without_excessive_cost(self):
        events = []
        candidates = []
        for index in range(300):
            start = 10.0 + index * 3.0
            event = make_event(
                start,
                start + 1.0,
                core_start=start,
                core_end=start + 1.0,
                prefix=f"bulk-{index}",
                parameters={"context_seconds": 1.0, "index": index},
            )
            candidate = make_candidate(
                start,
                start + 1.0,
                events=[event],
                tag=f"bulk-{index}",
                parameters={"context_seconds": 1.0, "index": index},
                ranking={"score": 0.01, "rank": index + 1},
            )
            events.append(event)
            candidates.append(candidate)

        started = time.perf_counter()
        result = refine(*candidates, events=events, source_duration=1000.0)
        elapsed = time.perf_counter() - started
        self.assertEqual(len(result.candidates), 300)
        self.assertLess(elapsed, 20.0)
        canonical_hash(result.to_dict())

    def test_cancellation_stops_before_remaining_candidates(self):
        event = make_event(10.0, 12.0, core_start=10.0, core_end=12.0)
        candidates = [
            make_candidate(10.0 + index, 12.0 + index, events=[event], tag=f"cancel-{index}")
            for index in range(5)
        ]
        calls = 0

        def cancel():
            nonlocal calls
            calls += 1
            return calls >= 3

        result = refine(*candidates, events=[event], cancel=cancel)
        self.assertTrue(result.cancelled)
        self.assertEqual(result.evaluated_count, 2)
        self.assertTrue(any(item.startswith("cancelled") for item in result.diagnostics))

    def test_result_class_has_no_cancellation_state_in_stage5_style(self):
        result = br.RefinementResult()
        document = result.to_dict()
        self.assertFalse(document["cancelled"])
        self.assertFalse(has_forbidden_key(document))


if __name__ == "__main__":
    unittest.main()
