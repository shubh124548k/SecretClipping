"""Focused launcher tests for the no-B, no-relocation portable startup path."""
from __future__ import annotations

import ast
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import uuid
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
PACKAGE_DIR = APP_DIR.parent
_CANDIDATE_LAUNCHERS = (APP_DIR / 'Start SecretClipping.bat', PACKAGE_DIR / 'Start SecretClipping.bat')
LAUNCHER = next((path for path in _CANDIDATE_LAUNCHERS if path.is_file()), _CANDIDATE_LAUNCHERS[-1])
STAGING_SC = Path(
    'B:/SecretClipping/release_integration/20261129T165636Z/staged_candidate_20261130T091500Z/SC'
)
LOCAL = Path(os.environ.get('LOCALAPPDATA') or (Path.home() / 'AppData' / 'Local'))
FAKE_BACKEND = '''\
from http.server import BaseHTTPRequestHandler, HTTPServer
import json, os

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split('?')[0] == '/healthz':
            body = json.dumps({'ok': True, 'app': 'SecretClipping'}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()
    def log_message(self, *args):
        pass

HTTPServer(('127.0.0.1', int(os.environ.get('NEONCLIPPING_PORT', '62090'))), Handler).serve_forever()
'''


def _junction(link: Path, target: Path) -> None:
    result = subprocess.run(
        ['cmd', '/c', 'mklink', '/J', str(link), str(target)],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f'Could not create test junction {link}: {result.stdout}{result.stderr}')


def _remove_junction(link: Path) -> None:
    if link.exists():
        subprocess.run(['cmd', '/c', 'rmdir', str(link)], capture_output=True, timeout=30)


def _wait_for_health(port: int, timeout: float = 60.0) -> None:
    url = f'http://127.0.0.1:{port}/healthz'
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                payload = json.loads(response.read().decode('utf-8', 'replace'))
                if response.status == 200 and payload.get('ok') is True:
                    return
        except Exception as exc:
            last_error = exc
        time.sleep(0.25)
    raise AssertionError(f'Backend did not become healthy on port {port}: {last_error!r}')


def _stop_test_backend(log_root: Path) -> None:
    pid_file = log_root / 'backend.pid'
    if not pid_file.is_file():
        return
    try:
        pid = int(pid_file.read_text(encoding='utf-8').strip())
        os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass


def _storage_from_log(output: str) -> dict:
    for line in output.splitlines():
        if ' Storage: ' in line:
            return ast.literal_eval(line.split(' Storage: ', 1)[1])
    raise AssertionError('No storage description was written to the launcher log')


class LauncherSourceTests(unittest.TestCase):
    def test_launcher_has_no_b_relocation_or_drive_mapping(self) -> None:
        text = LAUNCHER.read_text(encoding='utf-8')
        for forbidden in (
            'B:\\SecretClipping',
            'drive B:',
            ':relocate_to_b',
            'xcopy ',
            'subst ',
            'NEONCLIPPING_SHORT_DRIVE=%%D:',
        ):
            self.assertNotIn(forbidden, text)

    def test_python_helper_uses_actual_install_location(self) -> None:
        text = (APP_DIR / 'portable_start.py').read_text(encoding='utf-8')
        for forbidden in ('project_boundary', 'B:\\', 'drive B'):
            self.assertNotIn(forbidden, text)
        self.assertIn('env.pop("NEONCLIPPING_SHORT_DRIVE", None)', text)
        self.assertIn('NEONCLIPPING_PORTABLE_INSTALL', text)
        self.assertIn('import storage', text)

    def test_app_exposes_storage_configuration(self) -> None:
        text = (APP_DIR / 'app.py').read_text(encoding='utf-8')
        self.assertIn("@app.get('/storage/config')", text)
        self.assertIn("@app.post('/storage/config')", text)
        self.assertIn('validated_writable_storage', text)
        html = (APP_DIR / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="storage-settings"', html)


@unittest.skipUnless(
    (STAGING_SC / 'py' / 'python.exe').is_file()
    and (STAGING_SC / 'sp' / 'yt_dlp' / '__init__.py').is_file()
    and (STAGING_SC / 'ffmpeg' / 'bin' / 'ffmpeg.exe').is_file()
    and LAUNCHER.is_file(),
    'bundled portable runtime and launcher are not available for a real launcher test',
)
class RealLauncherTests(unittest.TestCase):
    def _run_launcher(self, *, storage_root: Path | None) -> tuple[Path, Path, str]:
        base = Path(tempfile.mkdtemp(prefix='SC Launcher ü ', dir=LOCAL))
        install = base / 'My Different Folder'
        app = install / 'app'
        local_appdata = base / 'LocalAppData'
        app.mkdir(parents=True)
        local_appdata.mkdir(parents=True)
        links = [install / 'py', install / 'sp', install / 'ffmpeg']
        process: subprocess.Popen[str] | None = None
        try:
            shutil.copy2(LAUNCHER, install / LAUNCHER.name)
            for name in ('portable_start.py', 'storage.py'):
                shutil.copy2(APP_DIR / name, app / name)
            (app / 'app.py').write_text(FAKE_BACKEND, encoding='utf-8')
            _junction(links[0], STAGING_SC / 'py')
            _junction(links[1], STAGING_SC / 'sp')
            _junction(links[2], STAGING_SC / 'ffmpeg')

            port = 63200 + (uuid.uuid4().int % 700)
            env = os.environ.copy()
            for inherited in (
                'NEONCLIPPING_PROJECT_ROOT',
                'NEONCLIPPING_STORAGE_ROOT',
                'NEONCLIPPING_DATA_DIR',
                'NEONCLIPPING_STORAGE_CONFIG',
            ):
                env.pop(inherited, None)
            env['NEONCLIPPING_PORT'] = str(port)
            env['NEONCLIPPING_NO_BROWSER'] = '1'
            env['NEONCLIPPING_STARTUP_TIMEOUT'] = '60'
            env['LOCALAPPDATA'] = str(local_appdata)
            config = local_appdata / 'SecretClipping' / 'storage-location.json'
            env['NEONCLIPPING_STORAGE_CONFIG'] = str(config)
            if storage_root is not None:
                config.parent.mkdir(parents=True, exist_ok=True)
                config.write_text(
                    json.dumps({'storage_root': str(storage_root)}), encoding='utf-8'
                )
            process = subprocess.Popen(
                ['cmd', '/c', str(install / LAUNCHER.name)],
                cwd=str(LOCAL),
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0),
            )
            _wait_for_health(port)
            time.sleep(0.5)
            output = (install / 'logs' / 'startup.log').read_text(encoding='utf-8')
            self.assertIn(f'Install root: {install}', output)
            described = _storage_from_log(output)
            expected_root = storage_root.resolve() if storage_root is not None else install.resolve()
            self.assertEqual(Path(described['storage_root']), expected_root)
            self.assertEqual(Path(described['install_root']), install.resolve())
            self.assertNotIn('drive B', output)
            self.assertNotIn('B:\\SecretClipping', output)
            return base, install, output
        finally:
            _stop_test_backend(install)
            if process is not None and process.poll() is None:
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=20)
            for link in links:
                _remove_junction(link)
            shutil.rmtree(base, ignore_errors=True)
            if storage_root is not None and str(storage_root).startswith('A:'):
                shutil.rmtree(storage_root, ignore_errors=True)

    def test_first_run_from_custom_folder_on_c_drive(self) -> None:
        self._run_launcher(storage_root=None)

    def test_custom_storage_location_on_another_drive(self) -> None:
        other = Path('A:/SecretClippingLauncherTests') / ('custom ü ' + uuid.uuid4().hex)
        if not os.path.exists('A:\\'):
            self.skipTest('A: is not available on this computer')
        self._run_launcher(storage_root=other)


if __name__ == '__main__':
    unittest.main()
