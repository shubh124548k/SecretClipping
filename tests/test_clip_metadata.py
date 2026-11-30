import copy
import json
import time
import unittest
from collections.abc import Mapping

import boundary_refinement as br
import candidate_models as cm
import clip_metadata as meta
import context_events as ce
import evidence as ev
from timeline_checkpoint import canonical_hash

SOURCE = {"path": "sample.mp4", "size": 10}
FORBIDDEN_KEYS = {
    "viral",
    "viral_score",
    "viral_probability",
    "semantic_label",
    "clip_selection",
    "selected",
}


def region(start, end, status, signals=(), refs=()):
    return {
        "start": round(float(start), 6),
        "end": round(float(end), 6),
        "status": status,
        "reason": "test region",
        "signals": list(signals),
        "evidence_refs": list(refs),
    }


def make_record(
    record_id,
    evidence_type,
    *,
    events=(),
    status="ok",
    chunk_id="c0",
    start=0.0,
    end=60.0,
):
    return ev.EvidenceRecord(
        evidence_type=evidence_type,
        source_identity=dict(SOURCE),
        chunk_id=chunk_id,
        chunk_index=0,
        start=start,
        end=end,
        core_start=start,
        core_end=end,
        parameters={"tag": record_id},
        status=status,
        measurements={},
        events=list(events),
    ).validate()


def refs_from(*records):
    return tuple((record.record_id, record.evidence_type) for record in records)


def make_event(
    start,
    end,
    *,
    records,
    signals=("audio_peak",),
    prefix="event",
    buildup=None,
    aftermath=None,
    core=None,
    status="constructed",
    coverage=None,
):
    record_ids = [item[0] for item in records]
    evidence_refs = [
        {
            "record_id": record_id,
            "evidence_type": evidence_type,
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
            record_ids[0],
        )
        observations.append(
            {
                "observation_id": f"{prefix}-obs-{index}",
                "signal": signal,
                "start": round(float(start), 6),
                "end": round(float(end), 6),
                "chunk_id": "c0",
                "chunk_index": 0,
                "evidence_type": evidence_type,
                "record_id": record_id,
                "record_status": "ok",
                "strength": 0.5,
                "details": {"basis": "test"},
            }
        )
    if not observations:
        observations.append(
            {
                "observation_id": f"{prefix}-failed",
                "signal": "audio_activity",
                "start": start,
                "end": end,
                "chunk_id": "c0",
                "chunk_index": 0,
                "evidence_type": records[0][1],
                "record_id": record_ids[0],
                "record_status": "failed",
                "strength": None,
                "details": {"basis": "test"},
            }
        )
    default_coverage = {
        "status": "verified",
        "source": "session",
        "verified_intervals": [{"start": 0.0, "end": 60.0}],
        "gaps": [],
        "failed_chunks": [],
        "missing_chunks": [],
        "chunk_statuses": {"c0": "completed"},
    }
    structure = {
        "buildup": buildup or region(start, start, "unavailable"),
        "core": core or region(start, end, "supported" if signals else "uncertain", signals, record_ids),
        "aftermath": aftermath or region(end, end, "unavailable"),
        "classification": "temporal_position_only",
    }
    return ce.ContextEvent(
        source_identity=dict(SOURCE),
        start=start,
        end=end,
        chunk_ids=["c0"],
        evidence_refs=evidence_refs,
        observations=observations,
        continuity={"cross_chunk": False, "chunk_order": ["c0"]},
        structure=structure,
        coverage=dict(coverage or default_coverage),
        certainty={"level": "single_signal", "signals": ["audio"]},
        diagnostics=[],
        parameters={"context_seconds": 1.0, "tag": prefix},
        status=status,
    ).validate()


def make_candidate(start, end, *, events=(), records, tag="candidate"):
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
        source_identity=dict(SOURCE),
        status="ranked",
        start=start,
        end=end,
        duration=round(end - start, 6),
        event_ids=[event.event_id for event in events] or ["missing-event"],
        evidence_refs=refs,
        relationships={"basis": "stage4_event_continuity"},
        discovery={"basis": "core", "tag": tag},
        certainty={"level": "single_signal"},
        ranking={"score": 0.5, "rank": 1},
        validation={"status": "valid"},
        parameters={"context_seconds": 1.0, "tag": tag},
    ).validate()


def refine(candidate, *, events=(), records=(), config=None):
    return br.refine_boundaries(
        [candidate],
        events=list(events),
        evidence_records=list(records),
        source_duration=max(60.0, candidate.end + 1.0),
        config=config,
    ).candidates[0]


def word(start, end, text):
    return {"start": round(float(start), 6), "end": round(float(end), 6), "text": text}


def transcript(
    *words,
    source_identity=SOURCE,
    source_id="sample",
    origin="Local speech recognition",
    language="en",
):
    record = {
        "source_id": source_id,
        "origin": origin,
        "language": language,
        "words": list(words),
    }
    if source_identity is not None:
        record["source_identity"] = dict(source_identity)
    if source_id is None:
        record.pop("source_id")
    return record


def has_forbidden_key(value):
    if isinstance(value, Mapping):
        if any(str(key).casefold() in FORBIDDEN_KEYS for key in value):
            return True
        return any(has_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(has_forbidden_key(item) for item in value)
    return False


class MetadataConfigTests(unittest.TestCase):
    def test_config_defaults_and_serialization(self):
        config = meta.MetadataConfig.from_mapping(None)
        self.assertEqual(config.max_tags, 6)
        self.assertEqual(config.max_hashtags, 5)
        self.assertEqual(config.min_transcript_words_for_hook, 4)
        self.assertEqual(meta.MetadataConfig.from_mapping(config.to_dict()).to_dict(), config.to_dict())

    def test_config_validation_rejects_unsafe_values(self):
        invalid = [
            {"max_tags": -1},
            {"max_hashtags": 13},
            {"title_excerpt_words": True},
            {"max_hook_words": "ten"},
            {"include_time_range": 1},
        ]
        for item in invalid:
            with self.subTest(item=item), self.assertRaises((TypeError, ValueError)):
                meta.MetadataConfig.from_mapping(item)


class MetadataGenerationTests(unittest.TestCase):
    def test_metadata_representation_and_serialization(self):
        record = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        refs = refs_from(record)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[record])
        words = [
            word(10.0, 10.4, "the door opened"),
            word(10.4, 10.8, "and everyone stopped"),
            word(10.8, 11.2, "talking for a moment"),
        ]
        result = meta.generate_metadata(
            refined,
            events=[event],
            evidence_records=[record],
            transcripts=[transcript(*words)],
        )

        self.assertEqual(result.evaluated_count, 1)
        item = result.candidates[0]
        restored = meta.ClipMetadata.from_dict(item.to_dict())
        self.assertEqual(restored.to_dict(), item.to_dict())
        self.assertEqual(meta.metadata_documents([item.to_dict()])[0][0].to_dict(), item.to_dict())
        canonical_hash(result.to_dict())
        json.dumps(result.to_dict(), sort_keys=True)
        self.assertFalse(has_forbidden_key(result.to_dict()))

    def test_deterministic_generation_and_consistent_counts(self):
        audio = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        visual = make_record(
            "r-visual",
            "visual",
            events=[{"type": "scene_change", "start": 11.1, "end": 11.2}],
        )
        refs = refs_from(audio, visual)
        event = make_event(
            10.0,
            12.0,
            records=refs,
            signals=("audio_peak", "visual_scene_change"),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio, visual])
        words = [word(10.0, 10.5, "wait the door opened"), word(10.5, 11.0, "and the room stopped")]

        first = meta.generate_metadata(
            [refined],
            events=[event],
            evidence_records=[audio, visual],
            transcripts=[transcript(*words)],
        ).to_dict()
        second = meta.generate_metadata(
            [refined],
            events=[event],
            evidence_records=[visual, audio],
            transcripts=[transcript(*words)],
        ).to_dict()
        self.assertEqual(first, second)
        self.assertEqual(first["generated_count"] + first["fallback_count"], first["evaluated_count"])
        self.assertFalse(first["candidates"][0]["metadata_id"].startswith("bad"))

    def test_result_document_is_accepted_and_counts_are_exact(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs, tag="a")
        refined = refine(candidate, events=[event], records=[audio])
        ranked = br.RefinementResult(
            candidates=[refined],
            diagnostics=[],
            parameters={},
            evaluated_count=1,
            changed_count=0,
            unchanged_count=1,
            cancelled=False,
        )
        result = meta.generate_from_result(ranked.to_dict(), transcripts=[])
        self.assertEqual(result.evaluated_count, 1)
        self.assertEqual(result.candidates[0].candidate_id, candidate.candidate_id)

    def test_title_uses_supported_transcript_and_signals(self):
        audio = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        visual = make_record(
            "r-visual",
            "visual",
            events=[{"type": "scene_change", "start": 11.1, "end": 11.2}],
        )
        refs = refs_from(audio, visual)
        event = make_event(
            10.0,
            12.0,
            records=refs,
            signals=("audio_peak", "visual_scene_change"),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio, visual])
        words = [
            word(10.0, 10.4, "the door opened"),
            word(10.4, 10.8, "and everyone stopped"),
            word(10.8, 11.2, "talking for a moment"),
        ]
        result = meta.generate_metadata(
            refined,
            events=[event],
            evidence_records=[audio, visual],
            transcripts=[transcript(*words)],
        )
        title = result.candidates[0].title
        self.assertIn("door opened", title)
        self.assertIn("audio peak", title)
        self.assertIn("visual scene change", title)
        self.assertTrue(title.startswith("Clip 10.00-12.00s"))

    def test_description_is_clip_specific_without_semantic_claims(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        candidate = make_candidate(10.0, 12.0, events=[], records=refs)
        refined = refine(candidate, records=[audio])
        result = meta.generate_metadata(refined, evidence_records=[audio], transcripts=[])
        description = result.candidates[0].description
        self.assertIn("10.00-12.00s", description)
        self.assertIn("Supported evidence: analyzed audio evidence.", description)
        self.assertNotIn("Supplied transcript words", description)
        self.assertIn("no semantic interpretation is inferred", description)

    def test_tags_and_hashtags_are_relevant_and_normalized(self):
        audio = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        visual = make_record(
            "r-visual",
            "visual",
            events=[{"type": "scene_change", "start": 11.1, "end": 11.2}],
        )
        refs = refs_from(audio, visual)
        event = make_event(
            10.0,
            12.0,
            records=refs,
            signals=("audio_peak", "visual_scene_change"),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio, visual])
        result = meta.generate_metadata(
            refined,
            events=[event],
            evidence_records=[audio, visual],
            transcripts=[transcript(word(10.0, 10.5, "the door opened"))],
        )
        item = result.candidates[0]
        self.assertIn("audio-peak", item.tags)
        self.assertIn("visual-scene-change", item.tags)
        self.assertIn("transcript", item.tags)
        self.assertEqual(len(item.tags), len(set(item.tags)))
        self.assertEqual(item.hashtags, [f"#{tag}" for tag in item.tags[:5]])
        for generic in ("gaming", "viral", "youtube", "gta"):
            self.assertNotIn(generic, item.tags)

    def test_hook_from_transcript_is_extracted_and_marked_as_spoken(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        words = [
            word(10.0, 10.4, "but actually"),
            word(10.4, 10.8, "wait the door"),
            word(10.8, 11.2, "opened suddenly"),
            word(11.2, 11.6, "and everyone stopped"),
        ]
        result = meta.generate_metadata(refined, transcripts=[transcript(*words)])
        item = result.candidates[0]
        self.assertEqual(item.hook_kind, "transcript_extract")
        self.assertTrue(item.hook_is_spoken_quote)
        self.assertTrue(item.hook_text)
        self.assertIn("curation.extract_hook", item.hook_basis)

    def test_generated_caption_hook_is_not_marked_as_speech(self):
        audio = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        result = meta.generate_metadata(refined, evidence_records=[audio], transcripts=[])
        item = result.candidates[0]
        self.assertEqual(item.hook_kind, "generated_caption")
        self.assertFalse(item.hook_is_spoken_quote)
        self.assertIn("audio peak", item.hook_text)

    def test_hook_is_unavailable_without_support(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        candidate = make_candidate(10.0, 12.0, events=[], records=refs)
        refined = refine(candidate, records=[audio])
        result = meta.generate_metadata(refined, transcripts=[])
        self.assertEqual(result.candidates[0].hook_kind, "unavailable")
        self.assertEqual(result.candidates[0].hook_text, "")

    def test_transcript_is_filtered_to_refined_interval(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        words = [
            word(9.0, 9.4, "before the clip"),
            word(9.95, 10.05, "crossing boundary"),
            word(10.1, 10.5, "inside one"),
            word(11.5, 11.9, "inside two"),
            word(12.5, 12.9, "after the clip"),
        ]
        result = meta.generate_metadata(refined, transcripts=[transcript(*words)])
        item = result.candidates[0]
        self.assertIn("inside one inside two", item.transcript_excerpt)
        self.assertNotIn("before the clip", item.transcript_excerpt)
        self.assertNotIn("crossing boundary", item.transcript_excerpt)
        self.assertNotIn("after the clip", item.transcript_excerpt)
        self.assertTrue(any("crossing refined clip boundaries" in item for item in result.diagnostics))

    def test_evidence_relevance_filters_nonpositive_wrong_source_and_outside_interval(self):
        good = make_record("r-audio", "audio")
        failed = make_record("r-visual", "visual", status="failed")
        other_source = ev.EvidenceRecord(
            evidence_type="audio",
            source_identity={"path": "other.mp4", "size": 10},
            chunk_id="c1",
            chunk_index=1,
            start=0.0,
            end=60.0,
            core_start=0.0,
            core_end=60.0,
            parameters={"tag": "other"},
            status="ok",
        ).validate()
        refs = refs_from(good)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[good])
        result = meta.generate_metadata(
            refined,
            evidence_records=[good, failed, other_source],
            transcripts=[],
        )
        item = result.candidates[0]
        self.assertIn("audio-evidence", item.tags)
        self.assertNotIn("visual-evidence", item.tags)
        self.assertTrue(any("different source" in item for item in result.diagnostics))
        self.assertTrue(any("not positive" in item for item in item.uncertainty["reasons"]))

    def test_buildup_core_and_aftermath_are_supported_only_when_verified(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(
            9.5,
            12.5,
            records=refs,
            signals=("audio_peak",),
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), [refs[0][0]]),
            aftermath=region(12.0, 12.5, "supported", ("audio_activity",), [refs[0][0]]),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        result = meta.generate_metadata(refined, events=[event], transcripts=[])
        item = result.candidates[0]
        for tag in ("buildup", "clip-core", "aftermath"):
            self.assertIn(tag, item.tags)
        self.assertIn("supported buildup", item.description)

    def test_uncertain_regions_do_not_become_positive_tags(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(
            9.5,
            12.5,
            records=refs,
            signals=("audio_peak",),
            buildup=region(9.5, 10.0, "uncertain", (), [refs[0][0]]),
            aftermath=region(12.0, 12.5, "uncertain", (), [refs[0][0]]),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        result = meta.generate_metadata(refined, events=[event], transcripts=[])
        item = result.candidates[0]
        self.assertNotIn("buildup", item.tags)
        self.assertNotIn("aftermath", item.tags)
        self.assertTrue(any("uncertain" in item for item in item.uncertainty["reasons"]))

    def test_uncertain_event_status_does_not_contribute_positive_signals(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(
            9.5,
            12.5,
            records=refs,
            signals=("audio_peak",),
            buildup=region(9.5, 10.0, "supported", ("audio_activity",), [refs[0][0]]),
            aftermath=region(12.0, 12.5, "supported", ("audio_activity",), [refs[0][0]]),
            status="uncertain",
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        item = meta.generate_metadata(refined, events=[event], transcripts=[]).candidates[0]
        for tag in ("buildup", "clip-core", "aftermath", "audio-peak"):
            self.assertNotIn(tag, item.tags)
        self.assertTrue(
            any("contextual event was uncertain" in item for item in item.uncertainty["reasons"])
        )

    def test_audio_only_evidence(self):
        audio = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        item = meta.generate_metadata(
            refined, events=[event], evidence_records=[audio], transcripts=[]
        ).candidates[0]
        self.assertIn("audio-peak", item.tags)
        self.assertNotIn("visual-scene-change", item.tags)
        self.assertNotIn("visual-evidence", item.tags)

    def test_visual_only_evidence(self):
        visual = make_record(
            "r-visual",
            "visual",
            events=[{"type": "scene_change", "start": 10.1, "end": 10.2}],
        )
        refs = refs_from(visual)
        event = make_event(10.0, 12.0, records=refs, signals=("visual_scene_change",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[visual])
        item = meta.generate_metadata(
            refined, events=[event], evidence_records=[visual], transcripts=[]
        ).candidates[0]
        self.assertIn("visual-scene-change", item.tags)
        self.assertNotIn("audio-peak", item.tags)
        self.assertNotIn("audio-evidence", item.tags)

    def test_mixed_evidence_raises_support_without_semantic_claims(self):
        audio = make_record("r-audio", "audio", events=[{"type": "peak", "start": 10.1, "end": 10.3}])
        visual = make_record(
            "r-visual",
            "visual",
            events=[{"type": "scene_change", "start": 11.1, "end": 11.2}],
        )
        refs = refs_from(audio, visual)
        event = make_event(
            10.0,
            12.0,
            records=refs,
            signals=("audio_peak", "visual_scene_change"),
        )
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio, visual])
        item = meta.generate_metadata(
            refined, events=[event], evidence_records=[audio, visual], transcripts=[]
        ).candidates[0]
        self.assertIn("audio-peak", item.tags)
        self.assertIn("visual-scene-change", item.tags)
        self.assertIn(item.confidence["level"], {"medium", "high"})
        self.assertFalse(has_forbidden_key(item.to_dict()))

    def test_gaps_and_uncovered_intervals_are_not_positive(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        coverage = {
            "status": "incomplete",
            "source": "session",
            "verified_intervals": [{"start": 0.0, "end": 60.0}],
            "gaps": [{"start": 10.5, "end": 11.5}],
            "failed_chunks": [],
            "missing_chunks": [],
        }
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",), coverage=coverage)
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        item = meta.generate_metadata(
            refined, events=[event], evidence_records=[audio], transcripts=[]
        ).candidates[0]
        self.assertNotIn("audio-evidence", item.tags)
        self.assertEqual(item.validation["status"], "incomplete")
        self.assertTrue(any("uncovered" in item for item in item.uncertainty["reasons"]))

    def test_weak_or_missing_evidence_uses_conservative_fallback(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        candidate = make_candidate(10.0, 12.0, events=[], records=refs)
        refined = refine(candidate, records=[audio])
        item = meta.generate_metadata(refined, transcripts=[]).candidates[0]
        self.assertEqual(item.title, "Clip segment with limited evidence")
        self.assertEqual(item.confidence["level"], "none")
        self.assertEqual(item.validation["status"], "incomplete")
        self.assertEqual(item.tags, [])
        self.assertEqual(item.hashtags, [])

    def test_empty_candidates(self):
        result = meta.generate_metadata([], transcripts=[])
        self.assertEqual(result.candidates, [])
        self.assertEqual(result.evaluated_count, 0)
        self.assertEqual(result.generated_count, 0)
        self.assertEqual(result.fallback_count, 0)

    def test_invalid_candidates_are_reported_or_rejected(self):
        with self.assertRaises(TypeError):
            meta.generate_metadata(object())
        outcome = meta.generate_metadata([object(), {"bad": "record"}], transcripts=[])
        self.assertEqual(outcome.candidates, [])
        self.assertTrue(any("ignored invalid refinement record" in item for item in outcome.diagnostics))
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        document = refined.to_dict()
        document["refinement_id"] = "tampered"
        result = meta.generate_metadata([document], transcripts=[])
        self.assertEqual(result.candidates, [])
        self.assertTrue(any("ignored invalid refinement record" in item for item in result.diagnostics))

    def test_timestamp_filtering_and_precision(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        words = [
            word(10.0000004, 10.4000001, "precise start"),
            word(11.9999996, 12.0000004, "precise end"),
        ]
        item = meta.generate_metadata(refined, transcripts=[transcript(*words)]).candidates[0]
        self.assertEqual(item.start, round(item.start, 6))
        self.assertEqual(item.end, round(item.end, 6))
        self.assertIn("precise start", item.transcript_excerpt)
        self.assertNotIn("precise end", item.transcript_excerpt)

    def test_no_invented_facts_or_unsupported_quotes(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        words = [word(10.0, 10.6, "the door opened"), word(10.6, 11.2, "and everyone stopped")]
        item = meta.generate_metadata(refined, transcripts=[transcript(*words)]).candidates[0]
        document = json.dumps(item.to_dict(), sort_keys=True)
        for fabricated in ("Paris", "GTA", "victory", "chase", "won the match"):
            self.assertNotIn(fabricated, document)
        if item.hook_kind == "generated_caption":
            self.assertFalse(item.hook_is_spoken_quote)
        else:
            self.assertTrue(all(part in " ".join(w["text"] for w in words) for part in item.hook_text.split()))

    def test_tag_normalization_and_deduplication(self):
        self.assertEqual(meta._normalise_tag("  Audio   PEAK! "), "audio-peak")
        self.assertEqual(meta._normalise_tag("###"), "")
        tags, hashtags = meta._build_tags(
            ["audio_peak", "audio_peak", "visual_scene_change", "unknown_signal"],
            meta.MetadataConfig.from_mapping(None),
        )
        self.assertEqual(tags, ["audio-peak", "visual-scene-change"])
        self.assertEqual(hashtags, ["#audio-peak", "#visual-scene-change"])

    def test_metadata_validation_rejects_tampering(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        item = meta.generate_metadata(refined, transcripts=[]).candidates[0]

        bad_id = item.to_dict()
        bad_id["metadata_id"] = "tampered"
        with self.assertRaises(ValueError):
            meta.ClipMetadata.from_dict(bad_id)
        bad_interval = item.to_dict()
        bad_interval["end"] = bad_interval["start"]
        with self.assertRaises(ValueError):
            meta.ClipMetadata.from_dict(bad_interval)
        bad_hook = item.to_dict()
        bad_hook["hook_kind"] = "generated_caption"
        bad_hook["hook_is_spoken_quote"] = True
        with self.assertRaises(ValueError):
            meta.ClipMetadata.from_dict(bad_hook)
        bad_tags = item.to_dict()
        bad_tags["tags"] = ["Audio Peak", "Audio Peak"]
        with self.assertRaises(ValueError):
            meta.ClipMetadata.from_dict(bad_tags)
        bad_hashtags = item.to_dict()
        bad_hashtags["hashtags"] = ["audio-peak"]
        with self.assertRaises(ValueError):
            meta.ClipMetadata.from_dict(bad_hashtags)

    def test_inputs_are_not_mutated(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidate = make_candidate(10.0, 12.0, events=[event], records=refs)
        refined = refine(candidate, events=[event], records=[audio])
        before_refined = copy.deepcopy(refined.to_dict())
        before_event = copy.deepcopy(event.to_dict())
        before_record = copy.deepcopy(audio.to_dict())
        words = [word(10.0, 10.5, "unchanged words")]
        transcript_record = transcript(*words)
        before_transcript = copy.deepcopy(transcript_record)

        meta.generate_metadata(
            refined,
            events=[event],
            evidence_records=[audio],
            transcripts=[transcript_record],
        )

        self.assertEqual(refined.to_dict(), before_refined)
        self.assertEqual(event.to_dict(), before_event)
        self.assertEqual(audio.to_dict(), before_record)
        self.assertEqual(transcript_record, before_transcript)

    def test_cancellation_returns_partial_results(self):
        audio = make_record("r-audio", "audio")
        refs = refs_from(audio)
        event = make_event(10.0, 12.0, records=refs, signals=("audio_peak",))
        candidates = [
            make_candidate(10.0 + index, 12.0 + index, events=[event], records=refs, tag=f"c{index}")
            for index in range(4)
        ]
        refined = [refine(item, events=[event], records=[audio]) for item in candidates]
        calls = 0

        def cancel():
            nonlocal calls
            calls += 1
            return calls >= 3

        result = meta.generate_metadata(refined, transcripts=[], cancel=cancel)
        self.assertTrue(result.cancelled)
        self.assertEqual(result.evaluated_count, 2)
        self.assertTrue(any(item.startswith("cancelled") for item in result.diagnostics))

    def test_large_workload_completes_without_excessive_cost(self):
        refined = []
        for index in range(200):
            start = 10.0 + index * 3.0
            audio = make_record(
                f"r-{index}",
                "audio",
                events=[{"type": "peak", "start": start + 0.1, "end": start + 0.2}],
            )
            refs = refs_from(audio)
            event = make_event(
                start,
                start + 1.0,
                records=refs,
                signals=("audio_peak",),
                prefix=f"bulk-{index}",
            )
            candidate = make_candidate(
                start,
                start + 1.0,
                events=[event],
                records=refs,
                tag=f"bulk-{index}",
            )
            refined.append(refine(candidate, events=[event], records=[audio]))

        started = time.perf_counter()
        result = meta.generate_metadata(refined, transcripts=[])
        elapsed = time.perf_counter() - started
        self.assertEqual(len(result.candidates), 200)
        self.assertLess(elapsed, 20.0)
        canonical_hash(result.to_dict())


if __name__ == "__main__":
    unittest.main()
