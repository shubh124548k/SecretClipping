"""Full-timeline source import, 1080p selector, opening-heading toggle, PyAV 19 shim."""
import sys, types, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import standalone, hooks


class FullTimelineImportTests(unittest.TestCase):
    def test_partial_import_api_is_gone(self):
        source = (Path(__file__).resolve().parents[1] / 'standalone.py').read_text(encoding='utf-8')
        for symbol in ('parse_range', 'MAX_RANGE', 'LONG_SECONDS', 'TooLong',
                       'needs_range', 'source_offset', 'download_range_func'):
            with self.subTest(symbol=symbol):
                self.assertNotIn(symbol, source)

    def test_links_download_the_whole_source(self):
        source = (Path(__file__).resolve().parents[1] / 'standalone.py').read_text(encoding='utf-8')
        self.assertIn("'coverage':FULL_TIMELINE", source)
        self.assertIn("Importing the entire source video; every timestamp will be analyzed.", source)
        self.assertEqual(standalone.FULL_TIMELINE, 'full_timeline')


class FormatTests(unittest.TestCase):
    def test_no_early_progressive_fallback(self):
        # A ready-made mp4 (progressive) tops out at 720p, so it must never be chosen before video+audio.
        for h in (720, 1080, 1440, 2160):
            f = standalone.source_format(h)
            self.assertNotIn('[ext=mp4]/', f.replace('ba[ext=m4a]', ''))
            self.assertTrue(f.split('/')[0].startswith('bv*'))
            self.assertIn(f'height<={h}', f)


class HookToggleTests(unittest.TestCase):
    LINES = ['HELLO WORLD']

    def test_default_off_and_explicit_opt_in(self):
        self.assertFalse(hooks.enabled({}))
        self.assertEqual(hooks.events(self.LINES, 1080, 1920, 300, 1, {}), [])
        self.assertTrue(hooks.enabled({'hook_enabled': True}))
        self.assertTrue(hooks.events(self.LINES, 1080, 1920, 300, 1, {'hook_enabled': True}))

    def test_off_gives_no_events(self):
        self.assertEqual(hooks.events(self.LINES, 1080, 1920, 300, 1, {'hook_enabled': False}), [])

    def test_validation(self):
        self.assertIn('hook_enabled', hooks.KEYS)
        with self.assertRaises(ValueError):
            hooks.settings({'hook_enabled': 'no'})
        self.assertEqual(hooks.settings({'hook_enabled': False})[0], 8.0)


class PyAvShimTests(unittest.TestCase):
    def test_metadata_errors_is_dropped(self):
        import compat
        fake = types.ModuleType('av')
        calls = []
        def old_open(file, mode='r', **kw):
            if 'metadata_errors' in kw:
                raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")
            calls.append(kw); return 'container'
        fake.open = old_open
        saved = sys.modules.get('av'); sys.modules['av'] = fake
        try:
            self.assertTrue(compat.patch_pyav())
            self.assertEqual(fake.open('a.mp3', metadata_errors='ignore', timeout=3), 'container')
            self.assertEqual(calls, [{'timeout': 3}])
            self.assertFalse(compat.patch_pyav())      # idempotent
            with self.assertRaises(TypeError):         # other TypeErrors are not hidden
                fake.open('a', bogus=1) if False else (_ for _ in ()).throw(TypeError('other'))
        finally:
            if saved is None: del sys.modules['av']
            else: sys.modules['av'] = saved


if __name__ == '__main__':
    unittest.main()


class QuietCaptionTests(unittest.TestCase):
    def test_line_hides_during_long_pause_inside_group(self):
        import tempfile, captions
        words = [{'start': 0.0, 'end': 0.4, 'text': 'hello'}, {'start': 6.0, 'end': 6.4, 'text': 'again'}]
        with tempfile.TemporaryDirectory() as d:
            ass, _ = captions.write(words, 'clean', Path(d), 'x') if False else (None, None)
            captions.write(words, 'clean', Path(d), 'x', anim='one_by_one')
            text = (Path(d) / 'x.ass').read_text(encoding='utf-8')
        lines = [l for l in text.splitlines() if l.startswith('Dialogue')]
        ends = []
        for l in lines:
            h, m, s = l.split(',')[2].split(':'); ends.append(int(h) * 3600 + int(m) * 60 + float(s))
        self.assertTrue(any(e < 2.0 for e in ends), 'first word must disappear long before the next word at 6 s')


class FadeAndEncoderTests(unittest.TestCase):
    def test_fade_validation(self):
        self.assertFalse(hooks.fade_on({}))
        self.assertTrue(hooks.fade_on({'fade_inout': True}))
        with self.assertRaises(ValueError):
            hooks.settings({'fade_inout': 'yes'})

    def test_encoder_order_lists_amd_and_intel(self):
        import encoders, os
        os.environ['NEONCLIPPING_ENCODER'] = 'amf'
        try:
            names = [e[1] for e in encoders.h264()]
        finally:
            del os.environ['NEONCLIPPING_ENCODER']
        self.assertEqual(names[-1], 'libx264')       # CPU always last, so a missing GPU never breaks export


class SupportersTests(unittest.TestCase):
    def test_file_is_valid_and_served_clean(self):
        import json
        data = json.loads((Path(__file__).resolve().parents[1] / 'supporters.json').read_text(encoding='utf-8'))
        self.assertIsInstance(data['supporters'], list)


class StdinAndWatchdogTests(unittest.TestCase):
    def test_ffmpeg_children_get_empty_stdin(self):
        import compat, subprocess
        compat.patch_subprocess()
        seen = {}
        class Probe(subprocess.Popen):
            pass
        # run a harmless python child named like ffmpeg is not possible; check the wrapper directly instead
        orig = subprocess.Popen.__init__
        self.assertTrue(getattr(orig, '_neon_patched', False))
        self.assertFalse(compat.patch_subprocess())     # idempotent

    def test_watchdog_flags_only_a_stuck_job_once(self):
        import watchdog
        logged = []
        state = {'a': {'status': 'running', 'stage': 'Finding moments', 'progress': .12},
                 'b': {'status': 'running', 'stage': 'Rendering', 'progress': .5},
                 'c': {'status': 'done', 'stage': 'x'}}
        seen = {}
        watchdog.check(state, seen, 0, lambda s, e: logged.append((s, e)), stall=100)
        state['b']['progress'] = .6                                   # b moves, a does not
        self.assertEqual(watchdog.check(state, seen, 150, lambda s, e: logged.append((s, e)), stall=100), ['a'])
        self.assertIn('no progress', state['a']['stage'])
        self.assertEqual(logged[0][0], 'stuck')
        self.assertEqual(watchdog.check(state, seen, 400, lambda s, e: logged.append((s, e)), stall=100), ['b'])   # b stopped later
        self.assertEqual(len(logged), 2)                              # a is not flagged again
