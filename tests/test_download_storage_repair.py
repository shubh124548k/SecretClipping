"""Focused evidence tests for the real download heartbeat and storage layout.

These tests never touch YouTube. They exercise the exact state machine that the
frontend observes, using a fake yt-dlp wrapper and fake progress hooks.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import standalone  # noqa: E402
import storage  # noqa: E402


class DummyApp:
    def __init__(self):
        self.routes = {}
        self.neon = {}

    def _register(self, method, path):
        def decorate(handler):
            self.routes[(method, path)] = handler
            return handler
        return decorate

    def post(self, path):
        return self._register('post', path)

    def get(self, path):
        return self._register('get', path)


class FakeYDL:
    """Minimal yt-dlp stand-in that emits real progress-hook byte counts."""

    calls = 0

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def _write_source(self):
        source = Path(self.options['outtmpl'].replace('%(ext)s', 'mp4'))
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b'imported-source')
        return source

    def download(self, _urls):
        FakeYDL.calls += 1
        hook = self.options['progress_hooks'][0]
        hook({'status': 'downloading', 'downloaded_bytes': 512 * 1024,
              'total_bytes': 1024 * 1024, 'speed': 11 * 1024 * 1024, 'eta': 2,
              'info_dict': {'height': 720, 'vcodec': 'avc1', 'format_note': '720p'}})
        hook({'status': 'finished'})
        self._write_source()


def fake_storage(root: Path):
    processing = root / 'Processing'
    originals = root / 'downloads' / 'OriginalVideos'
    processing.mkdir(parents=True, exist_ok=True)
    originals.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(PROCESSING=processing, ORIGINAL_VIDEOS=originals,
                           publish_file=storage.publish_file)


class DownloaderStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=storage.TMP_ROOT, prefix='download-repair-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.state = {}
        self.app = DummyApp()
        FakeYDL.calls = 0
        self.patches = [
            mock.patch.object(standalone, 'storage', fake_storage(self.root)),
            mock.patch.object(standalone, 'live_state', return_value='finished'),
            mock.patch.object(standalone.ytdl, 'YDL', FakeYDL),
            mock.patch.object(standalone.subprocess, 'run',
                              return_value=subprocess.CompletedProcess([], 0, 'aac', '')),
        ]
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        standalone.attach(self.app, self.data, self.state,
                          lambda _path: {'w': 1280, 'h': 720, 'duration': 4.0})
        self.assertIn(('post', '/cancel/{job}'), self.app.routes)

    def test_canonical_youtube_identity_strips_tracking_and_route_variants(self):
        self.assertEqual(standalone.source_key('https://youtu.be/abc123?si=xyz'), 'youtube:abc123')
        self.assertEqual(standalone.source_key('https://www.youtube.com/watch?v=abc123&t=9'), 'youtube:abc123')
        self.assertEqual(standalone.source_key('https://www.youtube.com/live/abc123?si=xyz'), 'youtube:abc123')
        self.assertEqual(standalone.source_key('https://www.youtube.com/shorts/abc123'), 'youtube:abc123')
        self.assertNotEqual(standalone.source_key('https://youtu.be/abc123'),
                            standalone.source_key('https://youtu.be/different'))

    def test_inactivity_threshold_is_bounded_but_configurable(self):
        with mock.patch.dict(os.environ, {'SC_DOWNLOAD_STALL_SECONDS': '7'}, clear=False):
            self.assertEqual(standalone.stall_seconds(), 30)
        with mock.patch.dict(os.environ, {'SC_DOWNLOAD_STALL_SECONDS': '180'}, clear=False):
            self.assertEqual(standalone.stall_seconds(), 180)
        with mock.patch.dict(os.environ, {'SC_DOWNLOAD_STALL_SECONDS': '9999'}, clear=False):
            self.assertEqual(standalone.stall_seconds(), 900)

    def test_transient_errors_are_recoverable_while_blocks_are_not(self):
        self.assertTrue(standalone.is_transient('connection reset by peer'))
        self.assertTrue(standalone.is_transient('HTTP error 503'))
        self.assertFalse(standalone.is_transient('Sign in to confirm you are not a bot'))

    def test_successful_download_records_real_bytes_and_publishes_once(self):
        job, published = self.app.neon['download'](
            'https://youtu.be/abc123?si=tracking', 'jobbytes', 720)
        record = self.state[job]
        self.assertEqual(job, 'jobbytes')
        self.assertTrue(published.exists())
        self.assertEqual(record['download_status'], 'complete')
        self.assertEqual(record['downloaded_bytes'], 512 * 1024)
        self.assertEqual(record['total_bytes'], 1024 * 1024)
        self.assertEqual(record['speed_bytes_per_second'], 11 * 1024 * 1024)
        self.assertEqual(record['eta_seconds'], 2)
        self.assertFalse(record['stall_detected'])
        self.assertEqual(record['source_validation']['bytes'], len(b'imported-source'))
        request = json.loads((self.data / 'jobbytes.request.json').read_text(encoding='utf-8'))
        self.assertEqual(request['canonical_url'], 'youtube:abc123')
        self.assertEqual(request['download_path'],
                         str(self.root / 'downloads' / 'OriginalVideos' / 'jobbytes.mp4'))
        self.assertFalse((self.root / 'Processing' / 'jobbytes' / 'jobbytes.import.partial.mp4').exists())
        self.assertTrue((self.data / 'jobbytes.mp4').exists())

    def test_tracking_variant_reuses_saved_original_without_second_download(self):
        self.app.neon['download']('https://www.youtube.com/watch?v=abc123', 'firstimport', 720)
        self.assertEqual(FakeYDL.calls, 1)
        reused_id, _ = self.app.neon['download']('https://youtu.be/abc123?si=another', 'secondimport', 720)
        self.assertEqual(FakeYDL.calls, 1)
        self.assertEqual(reused_id, 'firstimport')
        self.assertEqual(self.state['secondimport']['download_status'], 'reused_cache')
        self.assertIn('Reused the saved original video.', self.state['secondimport']['message'])

    def test_no_new_bytes_is_reported_as_stall_and_then_cleared_on_success(self):
        observed = {}

        class StallingYDL(FakeYDL):
            def download(self, urls):
                FakeYDL.calls += 1
                hook = self.options['progress_hooks'][0]
                hook({'status': 'downloading', 'downloaded_bytes': 1024,
                      'total_bytes': 4096, 'speed': 0, 'eta': None, 'info_dict': {}})
                time.sleep(1.2)
                observed['during'] = dict(self_state['stalljob'])
                self._write_source()

        self_state = self.state
        with mock.patch.object(standalone, 'stall_seconds', return_value=1), \
             mock.patch.object(standalone, 'watchdog_seconds', return_value=0.05), \
             mock.patch.object(standalone.ytdl, 'YDL', StallingYDL):
            self.app.neon['download']('https://youtu.be/stallvideo', 'stalljob', 720)

        self.assertTrue(observed['during']['stall_detected'])
        self.assertEqual(observed['during']['download_status'], 'stalled')
        self.assertEqual(self.state['stalljob']['download_status'], 'complete')
        self.assertFalse(self.state['stalljob']['stall_detected'])
        self.assertNotIn('No new download data', self.state['stalljob']['message'])

    def test_user_cancel_stops_active_download_and_preserves_partial(self):
        self.state['canceljob'] = {'status': 'running', 'stage': 'Starting'}
        started = threading.Event()

        class CancelableYDL(FakeYDL):
            def download(self, urls):
                started.set()
                source = Path(self.options['outtmpl'].replace('%(ext)s', 'mp4'))
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(b'partial-import')
                for _ in range(80):
                    if self_state['canceljob'].get('cancel_requested'):
                        raise RuntimeError('Download canceled by user.')
                    time.sleep(0.02)

        self_state = self.state
        errors = []

        def run():
            try:
                self.app.neon['download']('https://youtu.be/cancelvideo', 'canceljob', 720)
            except Exception as error:
                errors.append(error)

        worker = threading.Thread(target=run, daemon=True)
        with mock.patch.object(standalone.ytdl, 'YDL', CancelableYDL):
            worker.start()
            self.assertTrue(started.wait(5), (self.state.get('canceljob'), errors))
            canceled = self.app.neon['cancel_import']('canceljob')
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(canceled['status'], 'canceled')
        self.assertEqual(self.state['canceljob']['status'], 'canceled')
        self.assertEqual(self.state['canceljob']['download_status'], 'canceled')
        self.assertIsNone(self.state['canceljob']['error'])
        self.assertTrue(errors)
        self.assertTrue((self.root / 'Processing' / 'canceljob' / 'source.mp4').exists())
        self.assertFalse((self.root / 'downloads' / 'OriginalVideos' / 'canceljob.mp4').exists())


class StorageLayoutTests(unittest.TestCase):
    def test_user_visible_folders_are_all_inside_storage_root(self):
        layout = storage.layout()
        expected = {'original_videos', 'processing', 'projects', 'exports', 'my_clips',
                    'data', 'cache', 'logs', 'settings'}
        self.assertTrue(expected.issubset(layout))
        for name, value in layout.items():
            if name == 'storage_root':
                continue
            path = Path(value)
            self.assertTrue(path.is_relative_to(storage.STORAGE_ROOT), (name, path))
        self.assertNotIn('\\runtime\\Python', '\\'.join(layout.values()))

    def test_publish_file_keeps_one_copy_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory(dir=storage.TMP_ROOT, prefix='publish-test-') as folder:
            root = Path(folder)
            source = root / 'source.mp4'
            source.write_bytes(b'same-bytes')
            published = root / 'published.mp4'
            mode = storage.publish_file(source, published)
            self.assertIn(mode, ('hardlink', 'copy'))
            self.assertEqual(published.read_bytes(), b'same-bytes')
            self.assertEqual(source.stat().st_size, published.stat().st_size)
            with self.assertRaises(storage.StorageError):
                storage.publish_file(root / 'other.mp4', published)


class FrontendContractTests(unittest.TestCase):
    def setUp(self):
        self.app_dir = ROOT

    def test_frontend_shows_real_download_states_and_cancel(self):
        js = (self.app_dir / 'app.js').read_text(encoding='utf-8')
        html = (self.app_dir / 'index.html').read_text(encoding='utf-8')
        for needle in ('downloadLabel', 'downloadDetail', 'formatBytes', '/cancel/',
                       'cancelActiveDownload', 'Cancelled', 'Retrying source download'):
            self.assertIn(needle, js, needle)
        for needle in ('id="cancel-import"', 'id="cancel-make"', 'id="storage-list"',
                       'Downloading', 'Stalled'):
            self.assertIn(needle, html, needle)

    def test_old_false_stall_message_and_fixed_45_second_watchdog_are_gone(self):
        source = (self.app_dir / 'standalone.py').read_text(encoding='utf-8')
        self.assertNotIn('The network or YouTube may be blocking this download', source)
        self.assertNotIn('idle>=45', source)
        for needle in ('SC_DOWNLOAD_STALL_SECONDS', 'download_status', 'stall_detected',
                       '/cancel/{job}', 'import.partial.mp4'):
            self.assertIn(needle, source, needle)


if __name__ == '__main__':
    unittest.main()
