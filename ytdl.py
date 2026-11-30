"""One place for every YouTube / yt-dlp call, so a "Sign in to confirm you're not a bot" block does not stop people.

What it does
1. Keeps yt-dlp fresh (YouTube changes often; an old yt-dlp is the most common reason downloads fail). Checked at most once a day.
2. Wraps yt-dlp in YDL, a drop-in for yt_dlp.YoutubeDL. When YouTube answers with the bot check (or a 403/429), it retries with
   other settings instead of failing: your own cookies (only if you set them up), then other YouTube player clients.
3. If everything is blocked it raises ONE short, readable message that says what to do (upload the MP4, use your browser login).

Optional cookies (never read unless you ask for them):
  NEONCLIPPING_COOKIES_BROWSER=chrome|edge|firefox|brave   use the login of that browser on this computer
  NEONCLIPPING_COOKIES_FILE=path\\to\\cookies.txt          a Netscape cookies.txt exported from your browser
  data/youtube_cookies.txt                                 same file, picked up automatically if it exists
  data/ytdl.json                                           {"cookies_browser": "chrome"} instead of environment variables
Set NEONCLIPPING_NO_AUTOUPDATE=1 to turn off the daily yt-dlp update.
"""
from pathlib import Path
import json, os, subprocess, sys, time
import storage

ROOT = storage.ROOT
DATA = storage.DATA
UPDATE_EVERY = 24 * 3600

def update_ytdlp(force=False):
    """pip-upgrade yt-dlp (with its YouTube helper extras) at most once a day. Silent and offline-safe."""
    if os.environ.get('NEONCLIPPING_NO_AUTOUPDATE') == '1' and not force:
        return False
    stamp = DATA / '.ytdlp_checked'
    try:
        if not force and time.time() - stamp.stat().st_mtime < UPDATE_EVERY:
            return False
    except OSError:
        pass
    ok = False
    try:
        r = subprocess.run([sys.executable, '-m', 'pip', 'install', '-U', 'yt-dlp[default]', '--quiet',
                            '--disable-pip-version-check', '--retries', '0', '--timeout', '8'],
                           capture_output=True, timeout=120)
        ok = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        stamp.write_text(time.strftime('%Y-%m-%d %H:%M:%S') + (' ok' if ok else ' failed'), encoding='utf-8')
    except OSError:
        pass
    return ok

update_ytdlp()          # must run before yt_dlp is imported so the new version is the one that loads
import yt_dlp
try:
    from yt_dlp.networking.exceptions import NoSupportingHandlers
except Exception:  # pragma: no cover - older yt-dlp
    NoSupportingHandlers = ()

BLOCK_MARKERS = ('not a bot', 'sign in to confirm', 'cookies-from-browser', 'http error 403', 'http error 429', 'too many requests')

def is_blocked(error):
    text = str(error).lower()
    return any(m in text for m in BLOCK_MARKERS)

def _no_supporting_handler_detail(error):
    """Return a readable detail for yt-dlp networking NoSupportingHandlers, or ''."""
    if not NoSupportingHandlers or not isinstance(error, NoSupportingHandlers):
        return ''
    parts = []
    for ue in getattr(error, 'unsupported_errors', []) or []:
        h = getattr(getattr(ue, 'handler', None), 'RH_NAME', None)
        msg = str(getattr(ue, 'msg', ue) or '').strip()
        if msg:
            parts.append(f'{msg}' + (f' ({h})' if h else ''))
    for xe in getattr(error, 'unexpected_errors', []) or []:
        parts.append(f'{type(xe).__name__}: {str(xe).strip()[:300]}')
    # Deduplicate while preserving order
    seen = set(); out = []
    for p in parts:
        k = p.lower()
        if k in seen: continue
        seen.add(k); out.append(p)
    return '; '.join(out)

def _config():
    saved = {}
    try:
        saved = json.loads((DATA / 'ytdl.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        pass
    browser = (os.environ.get('NEONCLIPPING_COOKIES_BROWSER') or saved.get('cookies_browser') or '').strip().lower()
    cookie_file = os.environ.get('NEONCLIPPING_COOKIES_FILE') or saved.get('cookies_file') or str(DATA / 'youtube_cookies.txt')
    return browser, cookie_file

def js_runtimes():
    """YouTube needs a JavaScript runtime to unlock every video quality. yt-dlp only looks for Deno by default; also allow Node."""
    import shutil
    found = {}
    for name in ('deno', 'node'):
        if shutil.which(name):
            found[name] = {}
    return found


def variants(base):
    """Option sets to try, best first. Each entry is (options, is_default)."""
    runtimes = js_runtimes()
    if runtimes and 'js_runtimes' not in base:
        base = {**base, 'js_runtimes': runtimes}
    browser, cookie_file = _config()
    out = []
    if Path(cookie_file).is_file():
        out.append(({**base, 'cookiefile': cookie_file}, False))
    if browser:
        out.append(({**base, 'cookiesfrombrowser': (browser,)}, False))
    out.append((dict(base), True))
    for clients in (['tv', 'web_safari'], ['ios'], ['mweb']):
        out.append(({**base, 'extractor_args': {'youtube': {'player_client': clients}}}, False))
    return out

GUIDE = ("YouTube blocked this download (its bot check). This happens on shared, mobile-data or VPN internet. Fix, easiest first: "
         "1) Click Upload video and upload the MP4 instead (always works). "
         "2) Sign in to YouTube in Chrome, then set NEONCLIPPING_COOKIES_BROWSER=chrome (Edge or Firefox also work) and restart "
         "(see README: YouTube bot check). "
         "3) Try another network (home Wi-Fi, VPN off). "
         "The tool already updated its downloader and tried several other YouTube modes.")

class YDL:
    """Drop-in for yt_dlp.YoutubeDL: supports `with YDL(opts) as y: y.extract_info(...)` and `y.download([...])`."""
    def __init__(self, opts=None):
        self.opts = dict(opts or {})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _run(self, fn):
        blocked = False
        first = None
        for options, is_default in variants(self.opts):
            try:
                with yt_dlp.YoutubeDL(options) as y:
                    return fn(y)
            except Exception as e:      # noqa: BLE001 - yt-dlp raises several error types
                first = first or e
                if is_blocked(e):
                    blocked = True
                    continue
                # NoSupportingHandlers means the request URL/scheme/extension is not supported
                # by available handlers, or handlers crashed unexpectedly. Retrying with different
                # YouTube client/cookie options won't fix URL-scheme/protocol support problems.
                if NoSupportingHandlers and isinstance(e, NoSupportingHandlers):
                    if not is_default:
                        continue
                    break
                if not is_default:      # cookies unreadable, client unsupported, ...: just try the next way
                    continue
                raise
        if blocked:
            detail = _no_supporting_handler_detail(first)
            msg = GUIDE
            if detail:
                msg += f' (Network detail: {detail})'
            raise RuntimeError(msg) from first
        detail = _no_supporting_handler_detail(first)
        if detail:
            raise RuntimeError('The video could not be downloaded because the network connection failed. '
                               'Check your internet connection, proxy/firewall settings, or upload the MP4 directly. '
                               f'(Network detail: {detail})') from first
        raise first

    def extract_info(self, url, download=True, **kw):
        return self._run(lambda y: y.extract_info(url, download=download, **kw))

    def download(self, urls):
        return self._run(lambda y: y.download(urls))
