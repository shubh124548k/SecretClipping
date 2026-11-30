"""Requested subtitle language must win over the video's declared language."""
import json
import unittest
from unittest.mock import patch

import captions_yt


TRACK = {"events": [
    {"tStartMs": 1000, "dDurationMs": 800, "segs": [{"utf8": "नमस्ते", "tOffsetMs": 0}]},
    {"tStartMs": 1800, "dDurationMs": 600, "segs": [{"utf8": "दोस्त"}]},
]}


class RequestedTrack(unittest.TestCase):
    def _select(self, language):
        urls = []
        info = {
            "language": "en",
            "automatic_captions": {
                "en-orig": [{"ext": "json3", "url": "http://track/en"}],
                "hi-orig": [{"ext": "json3", "url": "http://track/hi"}],
            },
            "subtitles": {},
        }

        class Response:
            def read(self, limit):
                return json.dumps(TRACK).encode("utf-8")

        def fake_urlopen(request, timeout):
            urls.append(request.full_url)
            return Response()

        with patch.object(captions_yt.urllib.request, "urlopen", side_effect=fake_urlopen):
            words = captions_yt.from_info(info, language)
        return urls, words

    def test_hinglish_selects_hindi_track_even_when_video_declares_english(self):
        urls, words = self._select("hinglish")
        self.assertEqual(urls, ["http://track/hi"])
        self.assertEqual([w["text"] for w in words], ["नमस्ते", "दोस्त"])

    def test_auto_falls_back_to_declared_language(self):
        urls, _ = self._select(None)
        self.assertEqual(urls, ["http://track/en"])

    def test_auto_without_declared_language_prefers_hindi_for_hinglish(self):
        urls = []

        class Response:
            def read(self, limit):
                return json.dumps(TRACK).encode("utf-8")

        def fake_urlopen(request, timeout):
            urls.append(request.full_url)
            return Response()

        info = {
            "language": "",
            "automatic_captions": {
                "en-orig": [{"ext": "json3", "url": "http://track/en"}],
                "hi-orig": [{"ext": "json3", "url": "http://track/hi"}],
            },
            "subtitles": {},
        }
        with patch.object(captions_yt.urllib.request, "urlopen", side_effect=fake_urlopen):
            captions_yt.from_info(info, None)
        self.assertEqual(urls, ["http://track/hi"])


class CueTiming(unittest.TestCase):
    def _read(self, payload, language=None):
        info = {
            "language": "hi",
            "automatic_captions": {"hi-orig": [{"ext": "json3", "url": "http://track/hi"}]},
            "subtitles": {},
        }

        class Response:
            def read(self, limit):
                return json.dumps(payload).encode("utf-8")

        with patch.object(captions_yt.urllib.request, "urlopen", return_value=Response()):
            return captions_yt.from_info(info, language)

    def test_segments_without_offsets_are_interpolated_not_collapsed(self):
        payload = {"events": [{"tStartMs": 1000, "dDurationMs": 4000, "segs": [
            {"utf8": "नमस्ते दोस्त"}, {"utf8": "क्या बात"},
        ]}]}
        words = self._read(payload, "hi")
        self.assertEqual(
            sorted(w["text"] for w in words),
            sorted(["नमस्ते", "दोस्त", "क्या", "बात"]),
        )
        self.assertGreater(len({w["start"] for w in words}), 1)

    def test_music_only_event_is_not_a_transcript(self):
        payload = {"events": [{"tStartMs": 0, "dDurationMs": 1000, "segs": [{"utf8": "[Music]"}]}]}
        self.assertIsNone(self._read(payload, "hi"))


if __name__ == "__main__":
    unittest.main()
