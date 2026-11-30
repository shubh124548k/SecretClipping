"""Focused contracts for full-timeline import, persistent defaults and Best Viral Moments."""
from __future__ import annotations

import unittest
from pathlib import Path

import candidate_ranking
import curation
import storage
import timeline

ROOT = Path(__file__).resolve().parents[1]


def _source(name: str) -> str:
    return (ROOT / name).read_text(encoding='utf-8')


class FullTimelineViralUx(unittest.TestCase):
    def test_source_segment_picker_and_two_hour_copy_are_removed(self):
        html = _source('index.html')
        app_js = _source('app.js')
        css = _source('style.css')
        standalone = _source('standalone.py')
        readme = _source('README.md')
        for needle in ('range-pick', 'range-start', 'range-end', 'range-go',
                       'From (h:mm:ss)', 'To (h:mm:ss)', 'Import this part'):
            with self.subTest(place='index.html', needle=needle):
                self.assertNotIn(needle, html)
        for needle in ('needs_range', 'range-pick', 'range-go', 'range-start', 'range-end', 'hms('):
            with self.subTest(place='app.js', needle=needle):
                self.assertNotIn(needle, app_js)
        self.assertNotIn('.range-pick', css)
        for needle in ('LONG_SECONDS', 'MAX_RANGE', 'TooLong', 'parse_range',
                       'source_offset', 'download_range_func'):
            with self.subTest(place='standalone.py', needle=needle):
                self.assertNotIn(needle, standalone)
        for needle in ('up to 2 hours', 'over 2 hours', 'pick the part',
                       'only the chosen sections', 'never downloads all'):
            with self.subTest(place='README.md', needle=needle):
                self.assertNotIn(needle, readme)
        for name in ('docs/guide/guide.html', 'docs/guide/build_guide.py'):
            with self.subTest(name=name):
                self.assertNotIn('Fast (default', _source(name))
                self.assertIn('Best Viral Moments', _source(name))

    def test_clip_boundary_editing_and_export_controls_are_preserved(self):
        html = _source('index.html')
        app_js = _source('app.js')
        app_py = _source('app.py')
        for needle in ('id="start"', 'id="end"', 'id="video"', 'id="export"', 'id="batch"'):
            with self.subTest(needle=needle):
                self.assertIn(needle, html)
        self.assertIn('function exportSettings(', app_js)
        self.assertIn("end-start>600", app_py)

    def test_ui_defaults_are_youtube_captions_strong_mode_and_best_viral_moments(self):
        html = _source('index.html')
        extras = _source('extras.js')
        app_js = _source('app.js')
        app_py = _source('app.py')
        standalone = _source('standalone.py')
        self.assertIn('<option value="fast" selected>YouTube captions (default)</option>', html)
        self.assertIn('<option value="strong" selected>', html)
        self.assertIn('<option value="best_viral_moments" selected>', extras)
        self.assertIn("acc='best' if b.get('accurate')=='best' else 'fast'", app_py)
        self.assertIn("mode=b.get('mode','strong')", app_py)
        self.assertIn("profile=b.get('moment_profile',curation.DEFAULT_PROFILE)", app_py)
        self.assertIn("mode=body.get('mode','strong')", standalone)
        self.assertIn("profile=body.get('moment_profile',curation.DEFAULT_PROFILE)", standalone)
        self.assertEqual(app_js.count("moment_profile:$('moment-profile')?.value||'best_viral_moments'"), 2)
        self.assertIn("moment_profile:$('moment-profile')?.value||'best_viral_moments'", extras)

    def test_timeline_plans_cover_long_sources_without_a_duration_cap(self):
        for duration in (7200.0, 36000.0, 54000.0):
            with self.subTest(duration=duration):
                plan = timeline.plan_timeline(duration)
                timeline.validate_plan(plan)
                self.assertEqual(plan.chunks[0].start, 0.0)
                self.assertEqual(plan.chunks[-1].end, duration)
                self.assertEqual(round(timeline.planned_core_seconds(plan), 6), duration)

    def test_incomplete_coverage_is_reported_not_silently_accepted(self):
        stage = _source('stage_engine.py')
        self.assertIn('Stage output withheld: timeline coverage is not complete', stage)
        self.assertIn('profile_config = curation.ranking_config(str(profile))', stage)

    def test_best_viral_moments_reuses_only_existing_ranking_signals(self):
        config = curation.ranking_config('best_viral_moments')
        self.assertTrue(set(config['weights']).issubset(set(candidate_ranking.DEFAULT_WEIGHTS)))
        for name in ('curation.py', 'candidate_ranking.py', 'stage_engine.py'):
            with self.subTest(name=name):
                self.assertNotIn('viral_score', _source(name))
                self.assertNotIn('viral_probability', _source(name))

    def test_managed_storage_stays_under_the_b_drive_project(self):
        self.assertEqual(storage.PROJECT_ROOT.drive.upper(), 'B:')
        self.assertTrue(storage.DATA.is_relative_to(storage.PROJECT_ROOT))
        self.assertTrue(str(storage.DATA).lower().startswith('b:\\secretclipping'))


if __name__ == '__main__':
    unittest.main()
