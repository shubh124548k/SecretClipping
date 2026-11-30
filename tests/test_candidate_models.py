import copy
import json
import unittest

import candidate_models as cm

SOURCE = {"path": "sample.mp4", "size": 10}
FORBIDDEN_KEYS = {
    "viral",
    "viral_score",
    "viral_probability",
    "semantic_label",
    "clip_selection",
    "selected",
}


def make_candidate(**overrides):
    data = {
        "source_identity": dict(SOURCE),
        "start": 1.0,
        "end": 3.0,
        "duration": 2.0,
        "event_ids": ["event-a"],
        "evidence_refs": [
            {
                "record_id": "record-a",
                "evidence_type": "audio",
                "chunk_id": "chunk-000000",
                "status": "ok",
                "positive": True,
            }
        ],
        "relationships": {"basis": "stage4_event_continuity", "cross_chunk": False},
        "discovery": {"method": cm.DISCOVERY_METHOD, "basis": "core", "reason": "test window"},
        "support": {"events": []},
        "certainty": {"level": "single_signal", "signals": ["audio"], "reasons": []},
        "quality": {"components": {}},
        "ranking": {"score": 0.5, "rank": 1},
        "validation": {"status": "valid", "checks": ["interval"]},
        "diagnostics": [],
        "parameters": {"context_seconds": 1.0},
    }
    data.update(overrides)
    return cm.ClipCandidate(**data).validate()


def has_forbidden_key(value):
    if isinstance(value, dict):
        if any(str(key).lower() in FORBIDDEN_KEYS for key in value):
            return True
        return any(has_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(has_forbidden_key(item) for item in value)
    return False


class CandidateRecordTests(unittest.TestCase):
    def test_candidate_creation_and_json_round_trip(self):
        candidate = make_candidate()
        document = candidate.to_dict()
        restored = cm.ClipCandidate.from_dict(json.loads(json.dumps(document)))
        self.assertEqual(restored.to_dict(), document)
        self.assertEqual(restored.candidate_id, candidate.candidate_id)

    def test_identifier_is_deterministic_and_order_independent(self):
        first = make_candidate()
        second = make_candidate()
        self.assertEqual(first.candidate_id, second.candidate_id)
        reordered = make_candidate(
            event_ids=["event-a", "event-b"],
            evidence_refs=[
                {"record_id": "record-b", "evidence_type": "visual", "chunk_id": "chunk-1", "status": "ok", "positive": True},
                {"record_id": "record-a", "evidence_type": "audio", "chunk_id": "chunk-0", "status": "ok", "positive": True},
            ],
        )
        reordered_reverse = make_candidate(
            event_ids=["event-b", "event-a"],
            evidence_refs=[
                {"record_id": "record-a", "evidence_type": "audio", "chunk_id": "chunk-0", "status": "ok", "positive": True},
                {"record_id": "record-b", "evidence_type": "visual", "chunk_id": "chunk-1", "status": "ok", "positive": True},
            ],
        )
        self.assertEqual(reordered.candidate_id, reordered_reverse.candidate_id)

    def test_identifier_tracks_window_and_parameters(self):
        baseline = make_candidate()
        moved = make_candidate(start=1.5, end=3.5, duration=2.0)
        changed_parameters = make_candidate(parameters={"context_seconds": 2.0})
        self.assertNotEqual(baseline.candidate_id, moved.candidate_id)
        self.assertNotEqual(baseline.candidate_id, changed_parameters.candidate_id)

    def test_identifier_excludes_result_fields(self):
        baseline = make_candidate()
        changed = make_candidate(
            quality={"components": {"audio_activity": {"value": 0.9}}},
            ranking={"score": 0.9, "rank": 1},
            diagnostics=["different diagnostic"],
            status=cm.CandidateStatus.UNCERTAIN.value,
        )
        self.assertEqual(baseline.candidate_id, changed.candidate_id)

    def test_tampered_identifier_is_rejected(self):
        document = make_candidate().to_dict()
        document["candidate_id"] = "tampered"
        with self.assertRaises(ValueError):
            cm.ClipCandidate.from_dict(document)

    def test_interval_and_duration_consistency(self):
        with self.assertRaises(ValueError):
            make_candidate(start=3.0, end=3.0, duration=0.0)
        with self.assertRaises(ValueError):
            make_candidate(duration=99.0)
        with self.assertRaises(ValueError):
            make_candidate(start=float("nan"))

    def test_invalid_event_ids_and_statuses_are_rejected(self):
        with self.assertRaises(ValueError):
            make_candidate(event_ids=[])
        with self.assertRaises(ValueError):
            make_candidate(event_ids=["event-a", "event-a"])
        with self.assertRaises(ValueError):
            make_candidate(status="viral")

    def test_invalid_evidence_reference_is_rejected(self):
        with self.assertRaises(ValueError):
            make_candidate(evidence_refs=[{"record_id": "record-a", "evidence_type": "text", "chunk_id": "chunk-0"}])
        with self.assertRaises(ValueError):
            make_candidate(evidence_refs=[{"record_id": "", "evidence_type": "audio", "chunk_id": "chunk-0"}])

    def test_certainty_and_validation_statuses_are_constrained(self):
        with self.assertRaises(ValueError):
            make_candidate(certainty={"level": "certain"})
        with self.assertRaises(ValueError):
            make_candidate(validation={"status": "unknown"})
        valid = make_candidate(certainty={"level": "incomplete", "reasons": ["gap"]})
        self.assertEqual(valid.certainty["level"], "incomplete")

    def test_non_serializable_field_is_rejected(self):
        candidate = make_candidate()
        candidate.support = {"events": [object()]}
        with self.assertRaises(ValueError):
            candidate.validate()

    def test_window_helpers_are_exact(self):
        self.assertAlmostEqual(cm.window_intersection(0.0, 4.0, 3.0, 6.0), 1.0)
        self.assertAlmostEqual(cm.window_intersection(0.0, 2.0, 3.0, 6.0), 0.0)
        self.assertAlmostEqual(cm.window_iou(0.0, 4.0, 3.0, 6.0), 1.0 / 6.0)
        self.assertAlmostEqual(cm.window_iou(0.0, 4.0, 0.0, 4.0), 1.0)
        self.assertAlmostEqual(cm.window_iou(0.0, 4.0, 4.0, 8.0), 0.0)

    def test_no_forbidden_score_or_semantic_keys(self):
        self.assertFalse(has_forbidden_key(make_candidate().to_dict()))

    def test_status_enum_values(self):
        self.assertEqual(
            {item.value for item in cm.CandidateStatus},
            {"discovered", "uncertain", "incomplete", "ranked", "discarded"},
        )

    def test_coercion_accepts_objects_and_documents(self):
        candidate = make_candidate()
        self.assertEqual(cm.coerce_candidate(candidate).candidate_id, candidate.candidate_id)
        self.assertEqual(cm.coerce_candidate(candidate.to_dict()).candidate_id, candidate.candidate_id)
        with self.assertRaises(ValueError):
            cm.coerce_candidate(42)

    def test_candidate_documents_reports_bad_entries_without_discarding_good(self):
        good = make_candidate().to_dict()
        candidates, errors = cm.candidate_documents([good, {"broken": True}])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(candidates[0].candidate_id, make_candidate().candidate_id)

    def test_mutation_of_source_document_does_not_mutate_candidate(self):
        document = make_candidate().to_dict()
        snapshot = copy.deepcopy(document)
        candidate = cm.ClipCandidate.from_dict(document)
        document["discovery"]["basis"] = "mutated"
        self.assertEqual(candidate.discovery["basis"], snapshot["discovery"]["basis"])


if __name__ == "__main__":
    unittest.main()
