"""Test bootstrap: enforce the same B:-only storage policy as the app.

Importing storage before test collection pins TEMP/TMP/cache environment
variables to B:, so pytest temporary directories never land on C:.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import storage  # noqa: F401,E402  (deliberate: policy must run before tests import app modules)
