import json
import math
import unittest
from pathlib import Path

import evidence as ev
import timeline


def sample_chunk():
    return timeline.plan_timeline(10.0, 4.0, 1.0).chunks[0]


def sample_record(**overrides):
    values = {
        "evidence_type": ev.EvidenceType.AUDIO,
        "source_identity": {"path": "sample.mp4", "size": 10},
        "chunk": sample_chunk(),
        "parameters": {"window_seconds": 0.25},
        "status": ev.EvidenceStatus.OK,
        "measurements": {"mean_rms": 0.125, "windows": [{"start": 0.0, "rms": 0.125}]},
        "events": [{"type": "peak", "start": 0.0, "end": 0.25}],
        "errors": [],
        "elapsed_seconds": 0.01,
    }
    values.update(overrides)
    return ev.EvidenceRecord.create(**values)


class EvidenceSerialization(unittest.TestCase):
    def test_record_round_trip_is_json_serializable(self):
        record = sample_record()
        document = record.to_dict()
        text = json.dumps(document, sort_keys=True, allow_nan=False)
        restored = ev.EvidenceRecord.from_dict(json.loads(text))
        self.assertEqual(restored.to_dict(), document)
        self.assertEqual(restored.record_id, record.record_id)

    def test_record_id_is_deterministic_and_parameter_sensitive(self):
        first = sample_record()
        second = sample_record()
        changed = sample_record(parameters={"window_seconds": 0.5})
        self.assertEqual(first.record_id, second.record_id)
        self.assertNotEqual(first.record_id, changed.record_id)

    def test_missing_record_id_is_recomputed_and_tampering_rejected(self):
        record = sample_record()
        document = record.to_dict()
        document["record_id"] = ""
        rebuilt = ev.EvidenceRecord.from_dict(document)
        self.assertEqual(rebuilt.record_id, record.record_id)
        document["record_id"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "record_id"):
            ev.EvidenceRecord.from_dict(document)

    def test_non_serializable_fields_are_rejected(self):
        for field in ("source_identity", "parameters", "measurements"):
            with self.subTest(field=field):
                record = sample_record()
                setattr(record, field, {"bad": Path("x")})
                with self.assertRaises(ValueError):
                    record.validate()
        record = sample_record()
        record.measurements = {"nan": float("nan")}
        with self.assertRaises(ValueError):
            record.validate()

    def test_invalid_intervals_statuses_and_counters_are_rejected(self):
        cases = [
            {"start": 1.0},
            {"end": 0.0},
            {"core_start": -1.0},
            {"core_end": 10.0},
            {"status": "viral"},
            {"evidence_type": "semantic"},
            {"chunk_index": -1},
            {"chunk_index": True},
            {"elapsed_seconds": -1.0},
        ]
        for changes in cases:
            with self.subTest(changes=changes):
                record = sample_record()
                for name, value in changes.items():
                    setattr(record, name, value)
                with self.assertRaises(ValueError):
                    record.validate()

    def test_absence_statuses_are_valid_but_never_score_content(self):
        for status in (ev.EvidenceStatus.NO_AUDIO, ev.EvidenceStatus.NO_VIDEO, ev.EvidenceStatus.FAILED):
            with self.subTest(status=status):
                record = sample_record(status=status, measurements={})
                self.assertEqual(record.status, status.value)
                self.assertTrue(math.isfinite(record.elapsed_seconds))


if __name__ == "__main__":
    unittest.main()
