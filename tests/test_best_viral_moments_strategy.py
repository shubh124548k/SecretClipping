"""Focused checks for the distinct Best Viral Moments discovery strategy."""
from __future__ import annotations

import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

import curation
import stage_engine
import viral_moment_strategy
from context_events import ContextEvent

ROOT = Path(__file__).resolve().parents[1]
SOURCE = {"path": "strategy-source.mp4", "size": 10}


def make_event(start: float, end: float, *, tag: str, signal: str = "audio_peak") -> ContextEvent:
    return ContextEvent(
        source_identity=dict(SOURCE),
        status="constructed",
        start=start,
        end=end,
        chunk_ids=["chunk-000000"],
        evidence_refs=[
            {
                "record_id": "record-" + tag,
                "evidence_type": "audio",
                "chunk_id": "chunk-000000",
                "status": "ok",
            }
        ],
        observations=[
            {
                "observation_id": "obs-" + tag,
                "signal": signal,
                "start": start,
                "end": end,
                "strength": 0.4,
                "details": {},
            }
        ],
        continuity={
            "cross_chunk": False,
            "chunk_order": ["chunk-000000"],
            "links": [],
            "merged_fragments": 1,
            "blocked_by_gaps": [],
        },
        structure={
            name: {"status": status, "reason": "test", "signals": [], "evidence_refs": []}
            for name, status in (
                ("buildup", "supported"),
                ("core", "supported"),
                ("aftermath", "unavailable"),
            )
        },
        coverage={
            "status": "verified",
            "verified_intervals": [{"start": 0.0, "end": 120.0}],
            "gaps": [],
            "failed_chunks": [],
            "missing_chunks": [],
        },
        certainty={"level": "single_signal", "signals": ["audio"], "reasons": []},
    ).validate()


def make_words() -> list[dict[str, object]]:
    words: list[dict[str, object]] = []
    phrases = {
        1.0: "welcome back everyone today we are playing a game",
        24.0: "wait but suddenly the police chase crash finally",
        40.0: "let us keep talking about the plan",
        55.0: "actually no way haha that is funny secret",
        75.0: "thanks for watching see you next time",
    }
    for phrase_start, phrase in phrases.items():
        for index, text in enumerate(phrase.split()):
            start = phrase_start + index * 0.7
            words.append({"start": start, "end": start + 0.55, "text": text})
    return words


def make_hinglish_words() -> list[dict[str, object]]:
    """Local gaming commentary in Roman Hinglish and Devanagari code-switching."""
    words: list[dict[str, object]] = []
    phrases = {
        1.0: "bhai dekho yeh gameplay shuru",
        12.0: "लेकिन अचानक पुलिस आई",
        25.0: "hahaha mazaak tha bro",
        38.0: "sach mein galti thi samajh",
    }
    for phrase_start, phrase in phrases.items():
        for index, text in enumerate(phrase.split()):
            start = phrase_start + index * 0.7
            words.append({"start": start, "end": start + 0.55, "text": text})
    return words


def make_audio(path: Path, seconds: float = 12.0) -> None:
    rate = 8000
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = []
        for index in range(int(seconds * rate)):
            moment = index / rate
            loud = any(low <= moment < high for low, high in ((1, 2), (5, 6), (9, 10)))
            amplitude = 0.55 if loud else 0.02
            frames.append(struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * 440 * moment))))
        handle.writeframes(b"".join(frames))


class BestViralMomentsStrategy(unittest.TestCase):
    def test_transcript_beats_use_only_observed_cue_words(self):
        beats = viral_moment_strategy.build_beats(make_words(), source_duration=120.0, length=30.0)
        self.assertTrue(beats)
        self.assertTrue(any("tension" in beat.tags and "drama" in beat.tags for beat in beats))
        self.assertTrue(any("reaction" in beat.tags and "humour" in beat.tags for beat in beats))
        self.assertTrue(all(beat.text and beat.end > beat.start for beat in beats))

    def test_mixed_hinglish_gaming_commentary_produces_beats(self):
        beats = viral_moment_strategy.build_beats(make_hinglish_words(), source_duration=60.0, length=20.0)
        self.assertTrue(beats)
        self.assertTrue(any("tension" in beat.tags or "drama" in beat.tags for beat in beats))
        self.assertTrue(any("reaction" in beat.tags or "humour" in beat.tags for beat in beats))
        self.assertTrue(all(beat.text and beat.end > beat.start for beat in beats))

    def test_strategy_adds_beat_arcs_and_ranks_them_globally(self):
        words = make_words()
        events = [make_event(23.0, 28.0, tag="a"), make_event(54.0, 58.0, tag="b")]
        result = viral_moment_strategy.discover_and_rank(
            events,
            transcript_words=words,
            discovery_config={"max_candidate_seconds": 20.0},
            ranking_config={
                "preferred_min_seconds": 5.0,
                "preferred_max_seconds": 20.0,
                **curation.ranking_config("best_viral_moments"),
            },
            source_identity=SOURCE,
            source_duration=120.0,
            length=20.0,
            min_len=5.0,
        )
        beat_candidates = [
            item for item in result.candidates if item.discovery.get("basis") == viral_moment_strategy.BEAT_BASIS
        ]
        self.assertTrue(beat_candidates)
        self.assertEqual(result.parameters["strategy"], viral_moment_strategy.STRATEGY)
        self.assertGreater(result.parameters["beat_count"], 0)
        self.assertTrue(all(0.0 <= item.ranking["score"] <= 1.0 for item in result.candidates))
        self.assertTrue(all(item.ranking["method"] == viral_moment_strategy.RANKING_METHOD for item in result.candidates))
        self.assertTrue(any("transcript_beat" in item.quality["components"] for item in beat_candidates))
        self.assertTrue(any("setup_payoff" in item.quality["components"] for item in beat_candidates))
        self.assertEqual(
            [item.ranking["rank"] for item in result.candidates],
            list(range(1, len(result.candidates) + 1)),
        )

    def test_distinct_strategy_is_selected_only_for_best_viral_moments(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / "source.wav"
            make_audio(audio)
            words = [
                {"start": index * 1.1, "end": index * 1.1 + 0.7, "text": text}
                for index, text in enumerate("wait but finally police crash".split())
            ]
            from tests.test_stage9_integration import deterministic_extractor, make_audio as stage_make_audio

            stage_make_audio(audio)
            extractors = {"audio": deterministic_extractor("audio")}
            viral = stage_engine.run_pipeline(
                audio,
                data_dir=root / "viral",
                duration=12.0,
                length=10.0,
                min_len=4.0,
                motion=False,
                chunk_size=5.0,
                overlap=1.0,
                transcript_words=words,
                extractors=extractors,
            )
            self.assertTrue(viral.complete, viral.report.get("diagnostics"))
            self.assertEqual(
                viral.report["candidates"].get("strategy"),
                viral_moment_strategy.STRATEGY,
            )
            bases = {
                item.refinement.get("provenance", {}).get("discovery_basis")
                for item in viral.candidates
            }
            self.assertIn(viral_moment_strategy.BEAT_BASIS, bases)

            strong = stage_engine.run_pipeline(
                audio,
                data_dir=root / "strong",
                duration=12.0,
                length=10.0,
                min_len=4.0,
                motion=False,
                chunk_size=5.0,
                overlap=1.0,
                profile="strong_moment",
                transcript_words=words,
                extractors=extractors,
            )
            self.assertTrue(strong.complete, strong.report.get("diagnostics"))
            self.assertNotIn("strategy", strong.report["candidates"])
            strong_bases = {
                item.refinement.get("provenance", {}).get("discovery_basis")
                for item in strong.candidates
            }
            self.assertNotIn(viral_moment_strategy.BEAT_BASIS, strong_bases)

    def test_cache_headers_prevent_stale_handlers_and_ui_versions_are_busted(self):
        from fastapi.testclient import TestClient

        import app as app_module

        client = TestClient(app_module.app, client=("127.0.0.1", 50000))
        home = client.get("/")
        script = client.get("/assets/app.js")
        self.assertEqual(home.status_code, 200)
        self.assertEqual(script.status_code, 200)
        self.assertIn("no-store", home.headers.get("cache-control", ""))
        self.assertIn("no-store", script.headers.get("cache-control", ""))
        self.assertIn("v=20261126-facecam", home.text)

    def test_backend_dispatches_selected_profile_to_the_stage_engine(self):
        app_source = (ROOT / "app.py").read_text(encoding="utf-8")
        extras = (ROOT / "extras.js").read_text(encoding="utf-8")
        stage = (ROOT / "stage_engine.py").read_text(encoding="utf-8")
        self.assertIn("profile=b.get('moment_profile',curation.DEFAULT_PROFILE)", app_source)
        self.assertIn("profile,focus_brief,include_phrases,exclude_phrases)", app_source)
        self.assertIn("moment_profile:$('moment-profile')?.value||'best_viral_moments'", extras)
        self.assertIn('if str(profile) == "best_viral_moments":', stage)
        self.assertIn("import viral_moment_strategy", stage)
        self.assertIn("report[\"candidates\"][\"strategy\"]", stage)


if __name__ == "__main__":
    unittest.main()
