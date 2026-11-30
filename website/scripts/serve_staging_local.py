#!/usr/bin/env python3
"""Local-only staging server for the staged SecretClipping website.

This server exists only for isolated testing. It does three things the plain
`python -m http.server` did not:

1. Sends no-store cache headers so a browser cannot keep an old download page.
2. Redirects known superseded staged ZIP names to the current verified ZIP.
3. Answers /favicon.ico with 204 instead of a noisy 404.

No publication, deployment or external network activity is performed.
"""
from __future__ import annotations

import json
import sys
import urllib.parse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
META = json.loads((ROOT / "staged-release.json").read_text(encoding="utf-8"))
CURRENT = META["local_url"].lstrip("/").removeprefix("./")

LEGACY_ZIPS = {
    "downloads/SecretClipping-3.0.2-staged-20261129T165141Z.zip",
    "downloads/SecretClipping-3.0.2-staged-20261129T173927Z.zip",
    "downloads/SecretClipping-3.0.2-staged-20261130T002215Z.zip",
    "downloads/SecretClipping-3.0.2-staged-20261130T003309Z.zip",
}


class StagingHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def _dispatch(self) -> None:
        path = urllib.parse.urlsplit(self.path).path.lstrip("/")
        if path in LEGACY_ZIPS:
            self.send_response(302)
            self.send_header("Location", "/" + CURRENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.command == "HEAD":
            super().do_HEAD()
        else:
            super().do_GET()

    def do_GET(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
    handler = partial(StagingHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("0.0.0.0", port), handler)
    print(f"Serving staged site only: http://127.0.0.1:{port}/", flush=True)
    print(f"Current ZIP: /{CURRENT}", flush=True)
    print(f"Legacy ZIP redirects: {len(LEGACY_ZIPS)}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
