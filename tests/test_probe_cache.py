"""Repeated ffprobe reads of an unchanged file must not spawn repeated processes."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app


PAYLOAD = {
    "streams": [{"codec_type": "video", "width": 1280, "height": 720, "r_frame_rate": "30/1"}],
    "format": {"duration": "4.0"},
}


class ProbeCache(unittest.TestCase):
    def setUp(self):
        app._PROBE_CACHE.clear()

    def tearDown(self):
        app._PROBE_CACHE.clear()

    def test_unchanged_file_is_probed_once_and_cached_values_are_isolated(self):
        calls = []

        def fake_run(command, *args, **kwargs):
            calls.append(command)
            return SimpleNamespace(stdout=json.dumps(PAYLOAD))

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "clip.mp4"
            source.write_bytes(b"x")
            with patch.object(app.subprocess, "run", side_effect=fake_run):
                first = app.probe(source)
                raw = app._raw_probe(source)
                raw["streams"][0]["width"] = 1
                again = app.probe(source)
            self.assertEqual(len(calls), 1, calls)
            self.assertEqual(first, {"w": 1280, "h": 720, "duration": 4.0})
            self.assertEqual(again, first)

    def test_changed_file_is_probed_again(self):
        calls = []

        def fake_run(command, *args, **kwargs):
            calls.append(command)
            return SimpleNamespace(stdout=json.dumps(PAYLOAD))

        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "clip.mp4"
            source.write_bytes(b"x")
            with patch.object(app.subprocess, "run", side_effect=fake_run):
                app.probe(source)
                source.write_bytes(b"xx")
                app.probe(source)
            self.assertEqual(len(calls), 2, calls)


if __name__ == "__main__":
    unittest.main()
