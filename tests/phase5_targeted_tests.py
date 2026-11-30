"""Phase 5 targeted tests for real selective HSL, clarity and saturation mapping."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import look_enhancement as look

FFMPEG = shutil.which("ffmpeg")


def _masks(chain: str) -> set[str]:
    return set(re.findall(r"huesaturation=[^,]*colors=([a-z+]+)", chain or ""))


def _ppm(path: Path) -> None:
    patches = [(255, 80, 80), (80, 255, 255)]
    w = h = 48
    data = bytearray()
    for _ in range(h):
        for rgb in patches:
            data.extend(rgb * w)
    path.write_bytes(f"P6\n{w * 2} {h}\n255\n".encode() + bytes(data))


def _saturation(path: Path, vf: str | None) -> list[float]:
    cmd = [FFMPEG, "-hide_banner", "-v", "error", "-i", str(path)]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    out = []
    for i in range(2):
        vals = []
        for y in range(48):
            row = y * 48 * 2 * 3 + i * 48 * 3
            for x in range(48):
                r, g, b = raw[row + x * 3:row + x * 3 + 3]
                hi, lo = max(r, g, b), min(r, g, b)
                vals.append(0.0 if hi == 0 else (hi - lo) / hi)
        out.append(sum(vals) / len(vals))
    return out


class LookMappingTests(unittest.TestCase):
    def test_default_targets_are_safe_and_neutral_hsl_emits_no_filter(self):
        chain, evidence = look.video({})
        self.assertEqual(chain, "eq=saturation=1.030,unsharp=5:5:0.180:5:5:0")
        self.assertTrue(evidence["hsl_neutral"])
        self.assertIsNone(evidence["hsl_filter"])
        self.assertEqual(evidence["hsl_percent"], {name: 100.0 for name in look.HSL_RANGES})
        self.assertEqual(evidence["clarity_percent"], 100.0)
        self.assertEqual(evidence["clarity_unsharp_amount"], 0.18)
        self.assertEqual(evidence["overall_saturation"], 1.03)

    def test_non_neutral_hsl_is_applied_with_real_filter(self):
        chain, evidence = look.video({"hsl_red": 150})
        self.assertIn("huesaturation=", chain)
        self.assertIn("colors=r", evidence["hsl_filter"])
        self.assertFalse(evidence["hsl_neutral"])
        self.assertEqual(evidence["hsl_native_shifts"], {"r": 0.45})
        self.assertIn("lightness=1", evidence["hsl_filter"])

    def test_all_eight_ranges_have_native_mapping(self):
        expected = {
            "red": {"r"}, "orange": {"r", "y"}, "yellow": {"y"},
            "green": {"g"}, "cyan": {"c"}, "blue": {"b"},
            "purple": {"b", "m"}, "magenta": {"m"},
        }
        self.assertEqual(set(expected), set(look.HSL_RANGES))
        for name, masks in expected.items():
            _, evidence = look.video({"hsl_" + name: 140})
            self.assertEqual(_masks(evidence["hsl_filter"]), masks, name)
            self.assertTrue(evidence["hsl_native_shifts"], name)

    def test_positive_shift_cap_and_overlap_are_bounded(self):
        _, evidence = look.video({"hsl_red": 200, "hsl_orange": 200})
        self.assertLessEqual(max(evidence["hsl_native_shifts"].values()), 0.45)
        self.assertGreaterEqual(min(evidence["hsl_native_shifts"].values()), -1.0)
        self.assertEqual(evidence["hsl_native_shifts"]["r"], 0.45)
        _, low = look.video({"hsl_green": 0})
        self.assertEqual(low["hsl_native_shifts"], {"g": -1.0})

    def test_clarity_and_global_saturation_remain_distinct(self):
        _, clarity = look.video({"clarity": 50})
        self.assertEqual(clarity["clarity_unsharp_amount"], 0.09)
        self.assertIsNone(clarity["hsl_filter"])
        _, saturation = look.video({"global_saturation": 1.08})
        self.assertEqual(saturation["overall_saturation"], 1.08)
        self.assertIsNone(saturation["hsl_filter"])


@unittest.skipUnless(FFMPEG, "bundled ffmpeg is required")
class RealFilterTests(unittest.TestCase):
    def test_huesaturation_changes_target_colour_not_opposite_colour(self):
        with tempfile.TemporaryDirectory() as folder:
            ppm = Path(folder) / "patches.ppm"
            _ppm(ppm)
            before = _saturation(ppm, None)
            _, evidence = look.video({"hsl_red": 150})
            after = _saturation(ppm, evidence["hsl_filter"])
            self.assertGreater(after[0], before[0] + 0.02)
            self.assertLess(abs(after[1] - before[1]), 0.02)


if __name__ == "__main__":
    unittest.main()
