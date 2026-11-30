import copy
import json
import unittest
from pathlib import Path

import context_events as ce


def sample_observation(start=1.0, end=1.25, signal="audio_peak"):
    return {
        "observation_id": f"obs-{start}-{end}-{signal}",
        "signal": signal,
        "start": start,
        "end": end,
        "chunk_id": "chunk-000000",
        "chunk_index": 0,
        "evidence_type": "audio",
        "record_id": "record-audio",
        "record_status": "ok",
        "strength": 0.2,
        "details": {"rms": 0.2},
    }


def sample_event(**overrides):
    values = {
        "source_identity": {"path": "sample.mp4", "size": 10},
        "status": ce.EventStatus.CONSTRUCTED.value,
        "start": 1.0,
        "end": 1.25,
        "chunk_ids": ["chunk-000000"],
        "evidence_refs": [
            {
                "record_id": "record-audio",
                "evidence_type": "audio",
                "chunk_id": "chunk-000000",
                "status": "ok",
            }
        ],
        "observations": [sample_observation()],
        "continuity": {"cross_chunk": False, "merged_fragments": 1},
        "structure": {
            "buildup": {"start": 1.0, "end": 1.0, "status": "unavailable"},
            "core": {"start": 1.0, "end": 1.25, "status": "supported"},
            "aftermath": {"start": 1.25, "end": 1.25, "status": "unavailable"},
        },
        "coverage": {"status": "verified", "gaps": []},
        "certainty": {"level": "single_signal", "signals": ["audio"]},
        "diagnostics": [],
        "parameters": {"gap_tolerance": 0.75},
    }
    values.update(overrides)
    return ce.ContextEvent(**values).validate()


def contains_forbidden_key(value):
    forbidden = {"score", "rank", "viral", "candidate", "clip_selection", "semantic_label"}
    if isinstance(value, dict):
        if any(str(key).lower() in forbidden for key in value):
            return True
        return any(contains_forbidden_key(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_forbidden_key(item) for item in value)
    return False


class ContextEventSerialization(unittest.TestCase):
    def test_event_round_trip_is_json_serializable(self):
        event = sample_event()
        document = event.to_dict()
        text = json.dumps(document, sort_keys=True, allow_nan=False)
        restored = ce.ContextEvent.from_dict(json.loads(text))
        self.assertEqual(restored.to_dict(), document)
        self.assertEqual(restored.event_id, event.event_id)

    def test_event_id_is_deterministic_and_parameter_sensitive(self):
        first = sample_event()
        second = sample_event()
        changed = sample_event(parameters={"gap_tolerance": 1.5})
        self.assertEqual(first.event_id, second.event_id)
        self.assertNotEqual(first.event_id, changed.event_id)

    def test_missing_event_id_is_recomputed_and_tampering_rejected(self):
        event = sample_event()
        document = event.to_dict()
        document["event_id"] = ""
        self.assertEqual(ce.ContextEvent.from_dict(document).event_id, event.event_id)
        document["event_id"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "event_id"):
            ce.ContextEvent.from_dict(document)

    def test_non_serializable_fields_are_rejected(self):
        for field_name in ("source_identity", "parameters", "coverage", "certainty"):
            with self.subTest(field=field_name):
                event = sample_event()
                setattr(event, field_name, {"bad": Path("x")})
                with self.assertRaises(ValueError):
                    event.validate()
        event = sample_event()
        event.continuity = {"nan": float("nan")}
        with self.assertRaises(ValueError):
            event.validate()

    def test_invalid_intervals_statuses_and_collections_are_rejected(self):
        cases = [
            {"end": 1.0},
            {"start": -1.0},
            {"status": "viral"},
            {"chunk_ids": []},
            {"chunk_ids": ["chunk-000000", "chunk-000000"]},
            {"observations": []},
            {"diagnostics": ["ok", 3]},
            {"evidence_refs": [{"record_id": "", "evidence_type": "audio"}]},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                event = sample_event()
                for name, value in changes.items():
                    setattr(event, name, value)
                with self.assertRaises(ValueError):
                    event.validate()

    def test_observation_outside_event_interval_is_rejected(self):
        event = sample_event()
        observation = copy.deepcopy(event.observations[0])
        observation["start"] = 0.5
        event.observations = [observation]
        with self.assertRaisesRegex(ValueError, "inside the event"):
            event.validate()

    def test_event_carries_no_score_or_semantic_decision(self):
        document = sample_event().to_dict()
        self.assertFalse(contains_forbidden_key(document))


if __name__ == "__main__":
    unittest.main()
