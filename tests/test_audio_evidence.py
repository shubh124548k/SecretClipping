import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import audio_evidence
import evidence as ev
import timeline

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def run_ffmpeg(args):
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", *args],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )


def make_tone(path, amplitude, seconds, rate=8000, channels=1):
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={seconds}",
            "-af",
            f"volume={amplitude}",
            "-ar",
            str(rate),
            "-ac",
            str(channels),
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )


def make_variable(path):
    graph = (
        "[0:a]aresample=8000,volume=0.01[a0];"
        "[1:a]aresample=8000[a1];"
        "[2:a]aresample=8000,volume=4.0[a2];"
        "[a0][a1][a2]concat=n=3:v=0:a=1[out]"
    )
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=mono:sample_rate=8000:duration=1",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=880:duration=1",
            "-filter_complex",
            graph,
            "-map",
            "[out]",
            "-ar",
            "8000",
            "-ac",
            "1",
            "-c:a",
            "pcm_s16le",
            str(path),
        ]
    )


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg and ffprobe are required")
class AudioEvidenceExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dir = Path(cls.tmp.name)
        cls.variable = cls.dir / "variable.wav"
        cls.quiet = cls.dir / "quiet.wav"
        cls.loud = cls.dir / "loud.wav"
        cls.silent = cls.dir / "silent.wav"
        cls.mono_rate = cls.dir / "mono_22050.wav"
        cls.stereo = cls.dir / "stereo.wav"
        cls.five = cls.dir / "five.wav"
        cls.no_audio = cls.dir / "no_audio.mp4"
        cls.invalid = cls.dir / "invalid.wav"
        make_variable(cls.variable)
        make_tone(cls.quiet, 0.01, 2)
        make_tone(cls.loud, 0.5, 2)
        make_tone(cls.mono_rate, 0.2, 2, rate=22050)
        make_tone(cls.stereo, 0.2, 2, channels=2)
        make_tone(cls.five, 0.2, 5)
        run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "anullsrc=channel_layout=mono:sample_rate=8000:duration=2",
                "-c:a",
                "pcm_s16le",
                str(cls.silent),
            ]
        )
        run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=160x120:r=10:d=2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(cls.no_audio),
            ]
        )
        cls.invalid.write_text("not audio", encoding="utf-8")

    def extract(self, path, duration, chunk_size=None, overlap=0.0, **options):
        chunk_size = duration if chunk_size is None else chunk_size
        plan = timeline.plan_timeline(duration, chunk_size, overlap)
        source = {"path": str(path), "size": path.stat().st_size, "mtime": 1.0}
        return audio_evidence.extract_audio_evidence(
            source,
            plan.chunks[0],
            source_identity=source,
            **options,
        )

    def test_valid_audio_has_time_indexed_measurements(self):
        record = self.extract(self.variable, 3.0)
        self.assertEqual(record.status, ev.EvidenceStatus.OK.value)
        measurements = record.measurements
        self.assertEqual(measurements["windows_analyzed"], 12)
        self.assertGreater(measurements["peak_amplitude"], 0.4)
        self.assertIsNotNone(measurements["mean_rms"])
        for window in measurements["windows"]:
            self.assertGreaterEqual(window["start"], 0.0)
            self.assertGreater(window["end"], window["start"])
            self.assertLessEqual(window["end"], 3.000001)

    def test_quiet_and_loud_audio_are_distinguished(self):
        quiet = self.extract(self.quiet, 2.0)
        loud = self.extract(self.loud, 2.0)
        self.assertEqual(quiet.status, ev.EvidenceStatus.OK.value)
        self.assertEqual(loud.status, ev.EvidenceStatus.OK.value)
        self.assertGreater(loud.measurements["mean_rms"], quiet.measurements["mean_rms"] * 5)

    def test_variable_activity_produces_silence_and_transition_events(self):
        record = self.extract(self.variable, 3.0)
        types = {item["type"] for item in record.events}
        self.assertIn("silence", types)
        self.assertIn("quiet_to_loud", types)
        self.assertGreater(record.measurements["silence_seconds"], 0.5)

    def test_silent_audio_is_measured_without_fabricated_peaks(self):
        record = self.extract(self.silent, 2.0)
        self.assertEqual(record.status, ev.EvidenceStatus.OK.value)
        self.assertAlmostEqual(record.measurements["peak_amplitude"], 0.0, places=6)
        self.assertTrue(any(item["type"] == "silence" for item in record.events))

    def test_missing_audio_is_reported_as_absence(self):
        record = self.extract(self.no_audio, 2.0)
        self.assertEqual(record.status, ev.EvidenceStatus.NO_AUDIO.value)
        self.assertIsNone(record.measurements["peak_amplitude"])
        self.assertEqual(record.measurements["windows_analyzed"], 0)

    def test_mono_stereo_and_unusual_sample_rate_are_supported(self):
        mono = self.extract(self.mono_rate, 2.0)
        stereo = self.extract(self.stereo, 2.0)
        self.assertEqual(mono.status, ev.EvidenceStatus.OK.value)
        self.assertEqual(stereo.status, ev.EvidenceStatus.OK.value)
        self.assertEqual(mono.measurements["windows_analyzed"], 8)
        self.assertEqual(stereo.measurements["windows_analyzed"], 8)

    def test_chunk_boundaries_have_no_overlap_duplicate_windows(self):
        plan = timeline.plan_timeline(5.0, 2.5, 0.5)
        source = {"path": str(self.five), "size": self.five.stat().st_size, "mtime": 1.0}
        first = audio_evidence.extract_audio_evidence(source, plan.chunks[0], source_identity=source)
        second = audio_evidence.extract_audio_evidence(source, plan.chunks[1], source_identity=source)
        first_starts = {item["start"] for item in first.measurements["windows"]}
        second_starts = {item["start"] for item in second.measurements["windows"]}
        self.assertEqual(min(second_starts), 2.0)
        self.assertTrue(all(2.0 <= item["start"] < item["end"] <= 5.0 for item in second.measurements["windows"]))
        self.assertFalse(first_starts & second_starts)

    def test_long_duration_planning_does_not_decode_media(self):
        plan = timeline.plan_timeline(3600)
        self.assertEqual(len(plan.chunks), 7)
        self.assertEqual(plan.chunks[-1].end, 3600.0)
        timeline.validate_plan(plan)

    def test_invalid_audio_and_extractor_failure_are_honest(self):
        invalid = self.extract(self.invalid, 1.0)
        self.assertEqual(invalid.status, ev.EvidenceStatus.FAILED.value)
        self.assertTrue(invalid.errors)
        failed = self.extract(self.variable, 3.0, ffmpeg="missing-ffmpeg-stage3")
        self.assertEqual(failed.status, ev.EvidenceStatus.FAILED.value)
        self.assertTrue(failed.errors)

    def test_timestamps_match_the_source_activity_change(self):
        record = self.extract(self.variable, 3.0)
        transitions = [item for item in record.events if item["type"] == "quiet_to_loud"]
        self.assertTrue(transitions)
        self.assertTrue(all(1.75 <= item["start"] <= 2.25 for item in transitions))

    def test_processing_is_bounded_per_window(self):
        record = self.extract(self.variable, 3.0)
        measurements = record.measurements
        self.assertEqual(measurements["window_bytes"], 8000 * 0.25 * 2)
        self.assertLessEqual(measurements["pcm_bytes_read"], 3 * 8000 * 2 + measurements["window_bytes"])
        self.assertLessEqual(measurements["windows_analyzed"], measurements["expected_windows"] + 2)


if __name__ == "__main__":
    unittest.main()
