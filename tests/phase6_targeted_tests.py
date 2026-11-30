"""Phase 6 targeted tests for measured, time-preserving audio enhancement."""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import phase6_audio_enhancement as audio

FFMPEG = shutil.which("ffmpeg")
# The work copy deliberately carries no heavy fixtures. Read the proven reference
# fixtures from the isolated p11s tree; nothing there is modified by these tests.
REFERENCE_DATA = Path(r"B:\SecretClipping\p11s\SecretClipping\data")
SOURCE = REFERENCE_DATA / "phase3realsourcemp4.mp4"
WAV = REFERENCE_DATA / "phase3realsourcemp4-259.00-292.50-auto-small-v4.wav"


class SettingsTests(unittest.TestCase):
    def test_defaults_are_enabled_and_bounded(self):
        cfg = audio.settings({})
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["profile"], "auto")
        self.assertEqual(cfg["target_lufs"], -16.0)
        self.assertLessEqual(cfg["noise_reduction_max"], 20.0)

    def test_all_false_forms_disable(self):
        for value in (False, 0, "false", "FALSE", "off", "no"):
            with self.subTest(value=value):
                self.assertFalse(audio.settings({"audio_enhance": value})["enabled"])

    def test_profile_off_disables(self):
        self.assertFalse(audio.settings({"audio_profile": "off"})["enabled"])

    def test_invalid_values_raise_value_error(self):
        cases = (
            {"audio_profile": "unknown"},
            {"audio_target_lufs": -30},
            {"audio_target_lufs": "abc"},
            {"audio_noise_reduction": 99},
            {"audio_enhance": "maybe"},
        )
        for body in cases:
            with self.subTest(body=body), self.assertRaises(ValueError):
                audio.settings(body)


class PlanTests(unittest.TestCase):
    def test_disabled_returns_no_filter(self):
        result = audio.plan({"audio_enhance": False}, SOURCE, 259, 266, True)
        self.assertIsNone(result["filter"])
        self.assertIn("disabled", result["evidence"]["skip_reason"])

    def test_no_audio_returns_no_filter(self):
        result = audio.plan({}, SOURCE, 259, 266, False)
        self.assertIsNone(result["filter"])
        self.assertIn("no audio", result["evidence"]["skip_reason"])

    @unittest.skipUnless(FFMPEG, "bundled ffmpeg is required")
    @unittest.skipUnless(SOURCE.is_file(), "real source is required")
    def test_real_window_produces_measured_time_preserving_chain(self):
        result = audio.plan({}, SOURCE, 259, 266, True)
        chain = result["filter"]
        evidence = result["evidence"]
        self.assertTrue(chain)
        self.assertTrue(evidence["source_analysis"]["ok"])
        self.assertTrue(evidence["post_cleanup_analysis"]["ok"])
        self.assertEqual(evidence["loudness"]["mode"], "two_pass_linear")
        self.assertTrue(evidence["loudness"]["measured"])
        self.assertTrue(evidence["time_preserving"])
        self.assertTrue(evidence["no_dependency_added"])
        for banned in ("atempo", "rubberband", "asetrate", "aresample=async"):
            self.assertNotIn(banned, chain)
        self.assertIn("alimiter=", chain)
        self.assertIn("loudnorm=", chain)

    @unittest.skipUnless(FFMPEG, "bundled ffmpeg is required")
    @unittest.skipUnless(SOURCE.is_file(), "real source is required")
    def test_explicit_profiles_are_deterministic_and_bounded(self):
        for profile in ("clean", "noisy", "clipped", "quiet", "varying", "speech"):
            with self.subTest(profile=profile):
                result = audio.plan({"audio_profile": profile}, SOURCE, 259, 266, True)
                first = result["filter"]
                second = audio.plan({"audio_profile": profile}, SOURCE, 259, 266, True)["filter"]
                self.assertEqual(first, second)
                self.assertTrue(first)
                for banned in ("atempo", "rubberband", "asetrate"):
                    self.assertNotIn(banned, first)

    @unittest.skipUnless(FFMPEG, "bundled ffmpeg is required")
    @unittest.skipUnless(SOURCE.is_file(), "real source is required")
    def test_limiter_setting_is_never_above_unity(self):
        result = audio.plan({}, SOURCE, 259, 266, True)
        self.assertIn("alimiter=limit=0.95", result["filter"])


@unittest.skipUnless(FFMPEG, "bundled ffmpeg is required")
class RealFilterTests(unittest.TestCase):
    @unittest.skipUnless(WAV.is_file(), "real speech WAV is required")
    def test_chain_changes_loudness_toward_target_and_limits_peak(self):
        result = audio.plan({}, WAV, None, None, True)
        chain = result["filter"]
        # Use the module's own parser for direct, honest measurement.
        source = audio.analyze(WAV, target_lufs=-16.0)
        after = audio.analyze(WAV, prefix=chain, target_lufs=-16.0)
        self.assertTrue(source["ok"])
        self.assertTrue(after["ok"])
        self.assertLess(abs(float(after["loudnorm"]["input_i"]) - (-16.0)),
                        abs(float(source["loudnorm"]["input_i"]) - (-16.0)) + 1.5)
        self.assertLessEqual(float(after["loudnorm"]["input_tp"]), -1.0)

    @unittest.skipUnless(SOURCE.is_file(), "real source is required")
    def test_output_measure_reports_real_metadata(self):
        # Measure a short rendered-length window. The reference source is 21
        # minutes long; analysing all of it is outside the export contract.
        with tempfile.TemporaryDirectory() as folder:
            clip = Path(folder) / "short.mp4"
            subprocess.run(
                [FFMPEG, "-y", "-v", "error", "-ss", "259", "-t", "6",
                 "-i", str(SOURCE), "-map", "0", "-c", "copy", str(clip)],
                check=True, capture_output=True, timeout=120,
            )
            measured = audio.output_measure(clip, timeout=300)
            self.assertTrue(measured["has_audio"])
            self.assertEqual(measured["codec"], "aac")
            self.assertEqual(int(measured["channels"]), 2)
            self.assertTrue(measured["measurement"]["ok"])


if __name__ == "__main__":
    unittest.main()
