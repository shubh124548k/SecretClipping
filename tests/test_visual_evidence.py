import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import cv2

import evidence as ev
import timeline
import visual_evidence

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


def make_video(path, source, seconds):
    run_ffmpeg(
        [
            "-f",
            "lavfi",
            "-i",
            source,
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ]
    )


@unittest.skipUnless(FFMPEG and FFPROBE and cv2 is not None, "ffmpeg, ffprobe and OpenCV are required")
class VisualEvidenceExtraction(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dir = Path(cls.tmp.name)
        cls.static = cls.dir / "static.mp4"
        cls.motion = cls.dir / "motion.mp4"
        cls.scene = cls.dir / "scene.mp4"
        cls.odd = cls.dir / "odd.mp4"
        cls.audio_only = cls.dir / "audio_only.m4a"
        cls.invalid = cls.dir / "invalid.mp4"
        cls.corrupt = cls.dir / "corrupt.mp4"
        make_video(cls.static, "color=c=black:s=320x240:r=10:d=2", 2)
        make_video(cls.motion, "testsrc2=s=320x240:r=10:d=4", 4)
        make_video(cls.odd, "testsrc2=s=322x182:r=15:d=1", 1)
        run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "color=c=red:s=320x240:r=10:d=1",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=320x240:r=10:d=1",
                "-filter_complex",
                "[0:v][1:v]concat=n=2:v=1:a=0[out]",
                "-map",
                "[out]",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                str(cls.scene),
            ]
        )
        run_ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-vn",
                "-c:a",
                "aac",
                str(cls.audio_only),
            ]
        )
        cls.invalid.write_text("not video", encoding="utf-8")
        cls.corrupt.write_bytes(cls.scene.read_bytes()[:2000])

    def extract(self, path, duration, chunk_size=None, overlap=0.0, **options):
        chunk_size = duration if chunk_size is None else chunk_size
        plan = timeline.plan_timeline(duration, chunk_size, overlap)
        source = {"path": str(path), "size": path.stat().st_size, "mtime": 1.0}
        return visual_evidence.extract_visual_evidence(
            source,
            plan.chunks[0],
            source_identity=source,
            **options,
        )

    def test_valid_video_sampling_is_bounded(self):
        record = self.extract(self.motion, 4.0, chunk_size=2.5, overlap=0.5)
        self.assertEqual(record.status, ev.EvidenceStatus.OK.value)
        measurements = record.measurements
        self.assertGreater(measurements["frames_processed"], 1)
        self.assertLessEqual(measurements["frames_processed"], measurements["effective_frame_limit"])
        self.assertEqual(measurements["frame_bytes"], 160 * 90)
        for sample in measurements["sampled_frames"]:
            self.assertGreater(sample["end"], sample["start"])

    def test_static_frames_have_low_activity(self):
        record = self.extract(self.static, 2.0)
        self.assertEqual(record.status, ev.EvidenceStatus.OK.value)
        self.assertLess(record.measurements["mean_abs_diff"], 0.5)
        self.assertEqual(record.measurements["scene_change_count"], 0)

    def test_motion_has_more_activity_than_static_video(self):
        static = self.extract(self.static, 2.0)
        motion = self.extract(self.motion, 4.0, chunk_size=2.5, overlap=0.5)
        self.assertGreater(motion.measurements["mean_abs_diff"], static.measurements["mean_abs_diff"] + 0.5)

    def test_scene_change_is_detected_with_timestamp(self):
        record = self.extract(self.scene, 2.0)
        changes = [item for item in record.events if item["type"] == "scene_change"]
        self.assertGreaterEqual(len(changes), 1)
        self.assertTrue(all(0.75 <= item["start"] <= 1.25 for item in changes))

    def test_missing_video_is_reported_as_absence(self):
        record = self.extract(self.audio_only, 2.0)
        self.assertEqual(record.status, ev.EvidenceStatus.NO_VIDEO.value)
        self.assertIsNone(record.measurements["mean_abs_diff"])
        self.assertEqual(record.measurements["frames_processed"], 0)

    def test_invalid_and_corrupt_video_are_handled_honestly(self):
        invalid = self.extract(self.invalid, 1.0)
        self.assertEqual(invalid.status, ev.EvidenceStatus.FAILED.value)
        self.assertTrue(invalid.errors)
        corrupt = self.extract(self.corrupt, 2.0)
        self.assertIn(corrupt.status, (ev.EvidenceStatus.FAILED.value, ev.EvidenceStatus.DEGRADED.value))
        self.assertTrue(corrupt.errors)

    def test_fractional_chunk_boundaries_avoid_overlap_duplicates(self):
        plan = timeline.plan_timeline(4.0, 2.5, 0.5)
        source = {"path": str(self.motion), "size": self.motion.stat().st_size, "mtime": 1.0}
        first = visual_evidence.extract_visual_evidence(source, plan.chunks[0], source_identity=source)
        second = visual_evidence.extract_visual_evidence(source, plan.chunks[1], source_identity=source)
        first_starts = {item["start"] for item in first.measurements["sampled_frames"]}
        second_starts = {item["start"] for item in second.measurements["sampled_frames"]}
        self.assertEqual(min(second_starts), 2.5)
        self.assertTrue(all(2.0 <= item["start"] < item["end"] <= 4.0 for item in second.measurements["sampled_frames"]))
        self.assertFalse(first_starts & second_starts)

    def test_long_duration_planning_does_not_decode_media(self):
        plan = timeline.plan_timeline(3600)
        self.assertEqual(len(plan.chunks), 7)
        self.assertEqual(plan.chunks[-1].end, 3600.0)
        timeline.validate_plan(plan)

    def test_bounded_frame_processing_is_degraded_not_fabricated(self):
        record = self.extract(self.motion, 2.0, chunk_size=2.0, max_frames=2)
        self.assertEqual(record.status, ev.EvidenceStatus.DEGRADED.value)
        self.assertLessEqual(record.measurements["frames_processed"], 2)
        self.assertTrue(any("frame limit" in item for item in record.errors))

    def test_extraction_failure_is_reported(self):
        record = self.extract(self.motion, 2.0, ffmpeg="missing-ffmpeg-stage3")
        self.assertEqual(record.status, ev.EvidenceStatus.FAILED.value)
        self.assertTrue(record.errors)

    def test_unusual_dimensions_are_scaled_before_measurement(self):
        record = self.extract(self.odd, 1.0)
        self.assertEqual(record.status, ev.EvidenceStatus.OK.value)
        self.assertEqual(record.measurements["frame_bytes"], 160 * 90)
        self.assertLessEqual(record.measurements["frames_processed"], record.measurements["effective_frame_limit"])


if __name__ == "__main__":
    unittest.main()
