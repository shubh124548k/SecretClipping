"""Stage 9 integration contract and evidence tests.

All tests use temporary directories or in-memory data. No model, Ollama,
network, live service or artifact-producing e2e harness is used.
"""
import ast
import hashlib
import inspect
import json
import math
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import evidence as evidence_module
import smart
import stage_engine

ROOT = Path(__file__).resolve().parents[1]
LEGACY_CLIP_KEYS = {
    "start",
    "end",
    "rank",
    "score",
    "title",
    "transcript",
    "language",
    "words",
    "features",
    "reason",
    "stage_report",
}
STAGE_CLIP_KEYS = LEGACY_CLIP_KEYS | {"hook", "focus_match", "stage"}


def source_text(name):
    return (ROOT / name).read_text(encoding="utf-8")


def media_ready():
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def make_audio(path, *, seconds=12.0):
    """Create a deterministic WAV with three loud intervals using the stdlib."""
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


def make_media(path, *, seconds=12.0, audio_only=False):
    """Create a small real source; video is muxed locally with FFmpeg."""
    if audio_only:
        make_audio(path, seconds=seconds)
        return
    audio = path.with_name(path.stem + ".wav")
    make_audio(audio, seconds=seconds)
    command = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=size=160x90:rate=5:duration={seconds}",
        "-i", str(audio), "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", str(path),
    ]
    subprocess.run(command, check=True, capture_output=True, timeout=120)


class GateAContract(unittest.TestCase):
    def test_find_signature_is_unchanged(self):
        parameters = tuple(inspect.signature(smart.find).parameters)
        self.assertEqual(
            parameters,
            (
                "src",
                "duration",
                "count",
                "length",
                "report",
                "language",
                "data",
                "min_len",
                "motion",
                "words",
                "deep",
                "weights",
                "select",
                "profile",
                "brief",
                "includes",
                "excludes",
            ),
        )
        self.assertTrue(callable(smart._legacy_find))

    def test_three_production_call_sites_remain_tuple_consumers(self):
        app_tree = ast.parse(source_text("app.py"))
        standalone_tree = ast.parse(source_text("standalone.py"))

        def tuple_find_assignments(tree, names):
            found = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Assign) or not any(isinstance(target, ast.Tuple) for target in node.targets):
                    continue
                for element in ast.walk(node.value):
                    if not isinstance(element, ast.Call):
                        continue
                    name = element.func.id if isinstance(element.func, ast.Name) else getattr(element.func, "attr", "")
                    if name in names:
                        found.append((name, element))
                        break
            return found

        self.assertEqual(len(tuple_find_assignments(app_tree, {"find", "ai_found"})), 2)
        self.assertEqual(len(tuple_find_assignments(standalone_tree, {"find"})), 1)
        self.assertIn("if moments else find(", source_text("app.py"))

    def test_stage_adds_no_route_decorator_or_direct_pipeline_call(self):
        for name in ("app.py", "standalone.py"):
            tree = ast.parse(source_text(name))
            routes = []
            calls = []
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for decorator in node.decorator_list:
                        if isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute):
                            routes.append(decorator.func.attr)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    calls.append(node.func.attr)
            self.assertNotIn("stage", routes)
            for forbidden in ("run_pipeline", "build_events_from_session", "discover_and_rank", "refine_ranked_result"):
                self.assertNotIn(forbidden, calls)
            self.assertIn("status_fields", calls)

    def test_status_fields_are_additive_only(self):
        found = [
            {
                "stage_report": {
                    "coverage": {"status": "complete", "complete": True},
                    "diagnostics": ["one"],
                    "candidate_count": 4,
                    "chunk": {"planned": 2},
                    "retry": {"failed": 0},
                    "source_identity": {"path": "secret"},
                }
            }
        ]
        result = stage_engine.status_fields(found)
        self.assertEqual(set(result), set(stage_engine.STATUS_KEYS))
        self.assertEqual(result["candidate_count"], 4)
        self.assertNotIn("source_identity", result)

    def test_legacy_fallback_keeps_contract_when_stage_fails(self):
        def fake_rank(src, duration, count, length, report, motion, extra):
            return [
                {
                    "start": 0.0,
                    "end": 10.0,
                    "title": "Legacy",
                    "reason": "legacy activity",
                    "features": {"words": 0.5},
                }
                for _ in range(count)
            ]

        words = [
            {"start": index * 1.0, "end": index * 1.0 + 0.5, "text": f"word{index}"}
            for index in range(12)
        ]
        with patch.object(stage_engine, "run_pipeline", side_effect=RuntimeError("probe unavailable")), patch.object(
            smart, "rank", side_effect=fake_rank
        ), patch.object(smart, "_model", return_value=None):
            clips, engine = smart.find(
                "missing.mp4",
                20.0,
                2,
                10.0,
                lambda fraction, message: None,
                words=words,
            )
        self.assertIsInstance(engine, str)
        self.assertIn("legacy fallback", engine)
        self.assertTrue(clips)
        for clip in clips:
            self.assertTrue(LEGACY_CLIP_KEYS.issubset(clip))
            self.assertTrue(any("legacy finder retained" in item for item in clip["stage_report"]["diagnostics"]))


def deterministic_extractor(kind, fail_index=None):
    """Return a deterministic evidence extractor for recovery and cancellation tests."""

    def extract(source_identity, chunk, config):
        if fail_index is not None and chunk.index == fail_index:
            raise RuntimeError(f"synthetic {kind} decode failure")
        event_type = "peak" if kind == "audio" else "scene_change"
        event = {
            "type": event_type,
            "start": round(chunk.core_start, 6),
            "end": round(min(chunk.core_end, chunk.core_start + 3.0), 6),
        }
        if kind == "audio":
            event["rms"] = 0.25
        else:
            event["mean_abs_diff"] = 30.0
        return evidence_module.EvidenceRecord.create(
            kind,
            source_identity,
            chunk,
            {"extractor": "stage9-deterministic", "index": chunk.index},
            evidence_module.EvidenceStatus.OK.value,
            {"value": float(chunk.index + 1)},
            [event],
        )

    return extract


@unittest.skipUnless(media_ready(), "ffmpeg and ffprobe are required")
class GateBTimelineEvidence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir()
        self.media = Path(self.temp.name) / "source.mp4"
        make_media(self.media)

    def test_real_audio_and_visual_evidence_covers_every_chunk(self):
        result = stage_engine.run_pipeline(
            self.media,
            data_dir=self.data,
            duration=12.0,
            length=10.0,
            min_len=4.0,
            chunk_size=4.0,
            overlap=1.0,
        )
        self.assertTrue(result.complete)
        self.assertTrue(result.report["coverage"]["complete"])
        self.assertEqual(result.report["coverage"]["gap_seconds"], 0)
        self.assertEqual(result.report["chunk"]["processed"], result.report["chunk"]["planned"])
        self.assertGreaterEqual(result.report["evidence"]["record_count"], 4)
        types = set(result.report["evidence"]["evidence_types"])
        self.assertIn("audio", types)
        self.assertIn("visual", types)
        self.assertTrue(set(result.report["evidence"]["statuses"]).issubset({"ok", "degraded", "failed"}))
        self.assertTrue(stage_engine.evidence_path(stage_engine.default_checkpoint_path(self.data, result.report["session_id"])).is_file())

    def test_audio_only_motion_false_never_extracts_visual_evidence(self):
        audio = Path(self.temp.name) / "source.wav"
        make_media(audio, audio_only=True)
        result = stage_engine.run_pipeline(
            audio,
            data_dir=self.data,
            duration=12.0,
            length=10.0,
            min_len=4.0,
            motion=False,
            chunk_size=4.0,
            overlap=1.0,
        )
        self.assertTrue(result.complete)
        self.assertFalse(result.report["chunk"]["motion"])
        self.assertEqual(result.report["evidence"]["evidence_types"], ["audio"])
        self.assertGreaterEqual(result.report["evidence"]["record_count"], 2)


@unittest.skipUnless(media_ready(), "ffmpeg and ffprobe are required")
class GateCEventsCandidates(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir()
        self.media = Path(self.temp.name) / "source.mp4"
        make_media(self.media)
        self.result = stage_engine.run_pipeline(
            self.media,
            data_dir=self.data,
            duration=12.0,
            length=10.0,
            min_len=4.0,
            chunk_size=4.0,
            overlap=1.0,
        )

    def test_events_and_candidates_are_present_and_provenance_bounded(self):
        self.assertTrue(self.result.complete, self.result.report.get("diagnostics"))
        self.assertGreater(self.result.report["events"]["count"], 0)
        self.assertIn("candidates", self.result.report)
        for candidate in self.result.candidates:
            self.assertGreater(candidate.end, candidate.start)
            self.assertLessEqual(candidate.end, 12.1)
            self.assertTrue(candidate.refinement["provenance"]["ranking_score"] >= 0)
            self.assertTrue(candidate.event_ids)
            self.assertNotIn("viral", candidate.refinement)

    def test_all_discarded_candidates_are_counted_not_silently_dropped(self):
        report = self.result.report
        self.assertEqual(report["candidates"]["discovered"] + report["candidates"]["discarded"], report["candidates"]["evaluated"] + report["candidates"]["discarded"])
        self.assertIn("diagnostics", report["candidates"])
        self.assertIn("diagnostics", report["refinement"])


@unittest.skipUnless(media_ready(), "ffmpeg and ffprobe are required")
class GateDRefinementMetadata(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir()
        self.media = Path(self.temp.name) / "source.mp4"
        make_media(self.media)
        self.result = stage_engine.run_pipeline(
            self.media,
            data_dir=self.data,
            duration=12.0,
            length=10.0,
            min_len=4.0,
            chunk_size=4.0,
            overlap=1.0,
        )

    def test_refinement_and_metadata_retain_every_candidate(self):
        self.assertTrue(self.result.complete, self.result.report.get("diagnostics"))
        self.assertEqual(self.result.report["refinement"]["evaluated"], self.result.report["candidates"]["discovered"])
        total = self.result.report["metadata"]["generated"] + self.result.report["metadata"]["fallback"]
        self.assertEqual(total, len(self.result.candidates))
        known_records = set(self.result.report["evidence"]["record_ids"])
        for candidate in self.result.candidates:
            self.assertTrue(candidate.metadata.get("metadata_id"))
            self.assertTrue(candidate.refinement.get("refinement_id"))
            self.assertEqual(candidate.metadata.get("candidate_id"), candidate.refinement.get("candidate_id"))
            for record in candidate.evidence_records:
                self.assertIn(record["record_id"], known_records)

    def test_legacy_clip_uses_only_frozen_feature_names(self):
        self.assertTrue(self.result.candidates)
        clip = stage_engine.build_legacy_clip(
            self.result.candidates[0],
            report=self.result.report,
            words=[],
            language=None,
            brief="",
        )
        self.assertIsNotNone(clip)
        self.assertTrue(set(clip["features"]).issubset({"loud", "shout", "words", "motion", "flash", "strobe", "cuts", "llm", "chat"}))
        self.assertTrue(STAGE_CLIP_KEYS.issubset(clip))
        json.dumps(clip, allow_nan=False)


@unittest.skipUnless(media_ready(), "ffmpeg and ffprobe are required")
class GateFRecoveryCancellationDeterminism(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir()
        self.media = Path(self.temp.name) / "source.mp4"
        make_media(self.media)
        self.settings = {
            "data_dir": self.data,
            "duration": 12.0,
            "length": 10.0,
            "min_len": 4.0,
            "motion": False,
            "chunk_size": 5.0,
            "overlap": 1.0,
        }

    def test_partial_failure_is_visible_then_recovery_completes(self):
        failed = stage_engine.run_pipeline(
            self.media,
            extractors={"audio": deterministic_extractor("audio", fail_index=1)},
            **self.settings,
        )
        self.assertFalse(failed.complete)
        self.assertGreater(failed.report["coverage"]["gap_seconds"], 0)
        self.assertEqual(failed.report["retry"]["failed"], 1)
        self.assertTrue(any("chunk" in item for item in failed.report["diagnostics"]))
        recovered = stage_engine.run_pipeline(
            self.media,
            extractors={"audio": deterministic_extractor("audio")},
            **self.settings,
        )
        self.assertTrue(recovered.complete, recovered.report.get("diagnostics"))
        self.assertEqual(recovered.report["coverage"]["gap_seconds"], 0)
        self.assertGreater(recovered.report["retry"]["recovery_work"], 0)

    def test_cancellation_withholds_stage_output(self):
        result = stage_engine.run_pipeline(
            self.media,
            extractors={"audio": deterministic_extractor("audio")},
            cancel=lambda: True,
            **self.settings,
        )
        self.assertTrue(result.cancelled)
        self.assertFalse(result.complete)
        self.assertEqual(result.candidates, [])
        self.assertEqual(result.report["retry"]["processed"], 0)
        self.assertTrue(any("cancelled" in item.lower() for item in result.report["diagnostics"]))

    def test_short_window_is_supported(self):
        result = stage_engine.run_pipeline(
            self.media,
            extractors={"audio": deterministic_extractor("audio")},
            data_dir=self.data,
            duration=12.0,
            length=5.0,
            min_len=2.0,
            motion=False,
            chunk_size=4.0,
            overlap=1.0,
        )
        self.assertTrue(result.complete, result.report.get("diagnostics"))
        self.assertGreaterEqual(len(result.candidates), 1)

    def test_long_source_chunk_boundaries_are_verified(self):
        long_audio = Path(self.temp.name) / "long.wav"
        make_audio(long_audio, seconds=65.0)
        data = Path(self.temp.name) / "long_data"
        data.mkdir()
        result = stage_engine.run_pipeline(
            long_audio,
            data_dir=data,
            duration=65.0,
            length=30.0,
            min_len=10.0,
            motion=False,
            chunk_size=20.0,
            overlap=5.0,
            extractors={"audio": deterministic_extractor("audio")},
        )
        self.assertTrue(result.complete, result.report.get("diagnostics"))
        self.assertGreaterEqual(result.report["chunk"]["planned"], 4)
        self.assertEqual(result.report["chunk"]["processed"], result.report["chunk"]["planned"])
        self.assertEqual(result.report["coverage"]["gap_seconds"], 0)
        self.assertEqual(result.report["coverage"]["coverage_ratio"], 1.0)
        self.assertGreater(result.report["events"]["count"], 0)
        self.assertGreater(result.report["candidate_count"], 0)

    def test_identical_inputs_produce_identical_stable_documents(self):
        hashes = []
        for name in ("one", "two"):
            data = Path(self.temp.name) / name
            data.mkdir()
            result = stage_engine.run_pipeline(
                self.media,
                data_dir=data,
                extractors={"audio": deterministic_extractor("audio")},
                motion=False,
                duration=12.0,
                length=10.0,
                min_len=4.0,
                chunk_size=5.0,
                overlap=1.0,
            )
            self.assertTrue(result.complete)
            stable = {
                key: result.report[key]
                for key in ("source_identity", "coverage", "chunk", "retry", "events", "candidates", "refinement", "metadata")
            }
            hashes.append(hashlib.sha256(json.dumps(stable, sort_keys=True, allow_nan=False).encode()).hexdigest())
        self.assertEqual(hashes[0], hashes[1])


EXPECTED_ROUTES = frozenset({
    "/", "/ai/answers", "/ai/parts", "/analysis/{job}", "/analyze", "/assets/{name}",
    "/brands", "/bundles", "/bundles/{token}", "/cancel/{job}", "/captions/convert", "/captions/parse",
    "/clips/reedit", "/clips/{file}/edit", "/creators", "/creators/{cid}/auto",
    "/creators/{cid}/check", "/creators/{cid}/layout", "/creators/{cid}/remove",
    "/donate", "/export", "/facecam/detect", "/feedback", "/feedback/summary",
    "/healthz", "/highlight-source", "/highlights", "/hooks/suggest", "/layouts",
    "/library", "/link", "/live-active", "/live/start", "/live/{lid}",
    "/live/{lid}/clip-now", "/live/{lid}/stop", "/m", "/m/login", "/make",
    "/make/{job}", "/manifest.webmanifest", "/media/{id}", "/phone-icon.svg",
    "/phone/newpin", "/phone/status", "/preview/{job}/{index}", "/queue",
    "/queue/pause", "/queue/{job}/{action}", "/report/download", "/report/info",
    "/report/log", "/report/send", "/runtime", "/storage", "/storage/open/{kind}",
    "/status/{id}", "/supporters",
    "/text/{id}/{kind}", "/transcribe", "/transcripts/import", "/transcripts/load",
    "/transcripts/search", "/update/apply", "/update/cancel", "/update/recover",
    "/update/rollback", "/update/status", "/upload",
    "/upload-asset", "/vision/frame/{key}/{index}", "/vision/review", "/vision/status",
})


class GateGStatusCompatibility(unittest.TestCase):
    def test_openapi_paths_are_unchanged(self):
        import app as app_module
        self.assertEqual(frozenset(app_module.app.openapi()["paths"]), EXPECTED_ROUTES)

    def test_status_snapshot_survives_empty_filtered_clips(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data"
            data.mkdir()
            audio = root / "source.wav"
            make_audio(audio)
            result = stage_engine.run_pipeline(
                audio,
                data_dir=data,
                duration=12.0,
                length=10.0,
                min_len=4.0,
                motion=False,
                chunk_size=5.0,
                overlap=1.0,
                extractors={"audio": deterministic_extractor("audio")},
            )
            self.assertTrue(result.complete)
            status = stage_engine.status_fields([])
            self.assertEqual(set(status), set(stage_engine.STATUS_KEYS))
            self.assertTrue(status["coverage"]["complete"])
            self.assertEqual(status["candidate_count"], len(result.candidates))

    def test_handlers_only_add_approved_status_keys(self):
        app_source = source_text("app.py")
        standalone_source = source_text("standalone.py")
        self.assertIn("stage_status=stage_engine.status_fields(found)", app_source)
        self.assertIn("stage_status=smart.stage_engine.status_fields(clips)", standalone_source)
        self.assertEqual(app_source.count("**stage_status"), 4)
        self.assertEqual(standalone_source.count("**stage_status"), 1)
        self.assertNotIn("stage_engine.run_pipeline", app_source)
        self.assertNotIn("stage_engine.run_pipeline", standalone_source)


if __name__ == "__main__":
    unittest.main()
