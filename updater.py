"""Staged, endpoint-compatible in-app updater for SecretClipping (draft).

Design goals
------------
* Version detection uses an explicit signed-off release catalog and strict
  ``major.minor.patch`` versions. GitHub ``main`` SHAs are never used.
* Downloads are streamed into a ``.part`` file outside the replaceable app tree,
  with exact SHA-256 and size checks from the catalog.
* Only hosts explicitly configured by the operator are accepted. HTTPS is
  required by default. Loopback HTTP requires
  ``NEONCLIPPING_UPDATE_ALLOW_LOOPBACK=1``.
* A separate helper copied outside the app tree performs the install after the
  owning application process has exited. The helper owns verification, backup,
  adjacent swap, restart health check and rollback.
* Cancellation is accepted only before installation starts.

This file is a draft. All messages and log text are English.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

PRODUCT_ID = "SecretClipping"
CATALOG_SCHEMA = "secretclipping-update-catalog/1"
MANIFEST_SCHEMA = "secretclipping-update-manifest/1"
ARCHIVE_PREFIX = "SC/"
REQUIRED_ENTRIES = (ARCHIVE_PREFIX + "manifest.json", ARCHIVE_PREFIX + "app.py",
                    ARCHIVE_PREFIX + "index.html")

KEEP = frozenset({
    "data", "models", ".venv", "venv", "cache", "__pycache__", ".git",
    ".update-backup", ".neon_version", "server.log", "server.stdout.log",
    "server.stderr.log", "server-error.log", "version.json",
})
VERSION_PATTERN = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
RELEASE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
FILENAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,126}\.zip$", re.IGNORECASE)
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
LEGACY_SHA_PATTERN = re.compile(r"^[0-9a-fA-F]{40}$")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
RESERVED_WINDOWS_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                          *(f"LPT{i}" for i in range(1, 10))}

CATALOG_CACHE_SECONDS = 300
MAX_CATALOG_BYTES = 1024 * 1024
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024 * 1024
DOWNLOAD_BLOCK = 256 * 1024
CANCELLABLE_PHASES = frozenset({"checking", "downloading", "verifying", "staging"})

_lock = threading.RLock()
_cancel_event = threading.Event()
_parent_lock_handle: Any = None
_state: dict[str, Any] = {
    "stage": "", "error": "", "running": False, "done": False,
    "phase": "idle", "progress": 0, "bytes_downloaded": 0, "bytes_total": 0,
    "cancelable": False, "cancel_requested": False, "target_version": "",
    "current_version": "", "release_id": "", "updated_at": 0.0,
}
_catalog_cache: dict[str, Any] = {"url": "", "data": None, "at": 0.0}


class UpdateError(RuntimeError):
    """Safe, user-facing update failure."""


# --------------------------------------------------------------------------
# Small utilities (stdlib only)


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().upper()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with _long_path(path).open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest().upper()


def _long_path(path: Path) -> Path:
    text = os.fspath(path)
    return Path(text if text.startswith("\\\\?\\") else "\\\\?\\" + os.path.abspath(text))


def write_json(path: Path, data: Any) -> None:
    target = _long_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp." + uuid.uuid4().hex[:8])
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8", newline="\n")
    os.replace(temporary, target)


def read_json(path: Path) -> Any:
    return json.loads(_long_path(path).read_text(encoding="utf-8"))


def ensure_writable_path(path: Path, label: str) -> Path:
    resolved = Path(path).resolve()
    if not resolved.is_dir():
        raise UpdateError(f"{label} is not a directory: {resolved}")
    probe = resolved / f".sc-write-{uuid.uuid4().hex}"
    try:
        probe.write_bytes(b"")
    except OSError as exc:
        raise UpdateError(f"{label} is not writable: {resolved}") from exc
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
    return resolved


def ensure_within(root: Path, candidate: Path, label: str) -> Path:
    base = Path(root).resolve()
    target = Path(candidate).resolve()
    if target != base and base not in target.parents:
        raise UpdateError(f"{label} is outside the owned update root: {target}")
    return target


def ensure_disjoint(first: Path, second: Path, label: str) -> None:
    a, b = Path(first).resolve(), Path(second).resolve()
    if a == b or a in b.parents or b in a.parents:
        raise UpdateError(f"{label} must be outside the replaceable application tree.")


def process_alive(pid: int) -> bool:
    """Check whether a PID exists. Used only as a secondary ownership signal."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.OpenProcess(0x1000, 0, pid)
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return kernel32.GetLastError() == 5  # access denied still means the PID exists
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "") == "1"


def _allowed_hosts() -> frozenset[str]:
    raw = os.environ.get("NEONCLIPPING_UPDATE_HOSTS", "")
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


def _is_loopback(host: str) -> bool:
    return host.lower() in LOOPBACK_HOSTS


def validate_update_url(value: object, artifact_filename: str | None = None) -> str:
    """Validate a catalog or artifact URL against the operator allowlist."""
    if not isinstance(value, str) or not value.strip():
        raise UpdateError("Update URL must be a non-empty string.")
    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UpdateError("Update URL must use http or https.")
    if parsed.username or parsed.password:
        raise UpdateError("Update URL must not contain credentials.")
    if parsed.fragment:
        raise UpdateError("Update URL must not contain a fragment.")
    host = (parsed.hostname or "").lower()
    allowed = _allowed_hosts()
    if not allowed or host not in allowed:
        raise UpdateError("Update URL host is not in the configured allowlist.")
    loopback = _is_loopback(host)
    if parsed.scheme == "http" and not (loopback and _env_flag("NEONCLIPPING_UPDATE_ALLOW_LOOPBACK")):
        raise UpdateError("HTTPS is required unless loopback access is explicitly enabled.")
    if loopback and not _env_flag("NEONCLIPPING_UPDATE_ALLOW_LOOPBACK"):
        raise UpdateError("Loopback updates require NEONCLIPPING_UPDATE_ALLOW_LOOPBACK=1.")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise UpdateError("Update URL port is invalid.")
    path = unquote(parsed.path)
    if any(part == ".." for part in path.split("/")):
        raise UpdateError("Update URL contains path traversal.")
    if artifact_filename is not None:
        if path.rsplit("/", 1)[-1] != artifact_filename:
            raise UpdateError("Update URL filename does not match the catalog artifact filename.")
    return url


class _ValidatedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_update_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_url(url: str, timeout: float):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ValidatedRedirect())
    request = urllib.request.Request(url, headers={"User-Agent": "SecretClipping-Updater/1.0"})
    return opener.open(request, timeout=timeout)


def parse_version(value: object) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise UpdateError("Version must be a string.")
    match = VERSION_PATTERN.fullmatch(value.strip())
    if not match:
        raise UpdateError("Version must be major.minor.patch with numeric components.")
    return tuple(int(part) for part in match.groups())


def is_newer(current: str, candidate: str) -> bool:
    try:
        return parse_version(candidate) > parse_version(current)
    except UpdateError:
        return False


def current(root: Path) -> str:
    """Return the installed semantic version, or an empty string if unknown."""
    base = Path(root)
    try:
        raw = (_long_path(base / ".neon_version")).read_text(encoding="utf-8").strip()
    except OSError:
        raw = ""
    if VERSION_PATTERN.fullmatch(raw):
        return raw
    try:
        data = read_json(base / "version.json")
        raw2 = data.get("version", "")
        if VERSION_PATTERN.fullmatch(str(raw2).strip()):
            return str(raw2).strip()
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return ""


def is_legacy_version(root: Path) -> bool:
    """True when .neon_version still contains an old 40-character main SHA."""
    try:
        raw = (_long_path(Path(root) / ".neon_version")).read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return bool(LEGACY_SHA_PATTERN.fullmatch(raw))


def is_checkout(root: Path) -> bool:
    return (_long_path(Path(root) / ".git")).exists()


def work_root(root: Path) -> Path:
    override = os.environ.get("NEONCLIPPING_UPDATE_WORK_ROOT", "")
    if override:
        return ensure_writable_path(Path(override), "NEONCLIPPING_UPDATE_WORK_ROOT")
    base = Path(root).resolve()
    return ensure_writable_path(base.parent / (base.name + ".update-work"), "Update work root")


def cancel_flag_path(root: Path) -> Path:
    return work_root(root) / "cancel.flag"


def _status_path(root: Path) -> Path:
    return work_root(root) / "status.json"


def _write_status(root: Path) -> None:
    try:
        payload = dict(_state)
        payload["utc"] = utc_now()
        write_json(_status_path(root), payload)
    except Exception:  # status file is advisory; never fail an update because of it
        pass


def _helper_status_path(root: Path) -> Path:
    return work_root(root) / "helper_state.json"


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        data = read_json(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_status(root: Path) -> dict[str, Any]:
    return _read_json_file(_status_path(root))


def _set(**changes: Any) -> None:
    with _lock:
        _state.update(changes)
        _state["updated_at"] = time.time()


# --------------------------------------------------------------------------
# Catalog


def parse_release(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise UpdateError("Catalog release must be a JSON object.")
    required = ("version", "release_id", "released_on", "previous_version", "artifact", "manifest_sha256")
    missing = [name for name in required if name not in data]
    if missing:
        raise UpdateError("Catalog release is missing fields: " + ", ".join(missing))
    version = str(data["version"]).strip()
    parse_version(version)
    previous = str(data["previous_version"]).strip()
    parse_version(previous)
    release_id = str(data["release_id"])
    if not RELEASE_ID_PATTERN.fullmatch(release_id):
        raise UpdateError("Catalog release_id is invalid.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(data["released_on"])):
        raise UpdateError("Catalog released_on must be YYYY-MM-DD.")
    artifact = data["artifact"]
    if not isinstance(artifact, dict):
        raise UpdateError("Catalog artifact must be a JSON object.")
    artifact_required = ("url", "filename", "sha256", "size_bytes")
    missing = [name for name in artifact_required if name not in artifact]
    if missing:
        raise UpdateError("Catalog artifact is missing fields: " + ", ".join(missing))
    filename = str(artifact["filename"])
    if not FILENAME_PATTERN.fullmatch(filename) or filename.split(".", 1)[0].upper() in RESERVED_WINDOWS_NAMES:
        raise UpdateError("Catalog artifact filename is invalid.")
    checksum = str(artifact["sha256"])
    if not SHA256_PATTERN.fullmatch(checksum):
        raise UpdateError("Catalog artifact sha256 must be 64 hexadecimal characters.")
    size = artifact["size_bytes"]
    if isinstance(size, bool) or not isinstance(size, int) or not (0 < size <= MAX_ARTIFACT_BYTES):
        raise UpdateError("Catalog artifact size_bytes is invalid.")
    url = validate_update_url(artifact["url"], filename)
    manifest_sha = str(data["manifest_sha256"])
    if not SHA256_PATTERN.fullmatch(manifest_sha):
        raise UpdateError("Catalog manifest_sha256 must be 64 hexadecimal characters.")
    notes = data.get("notes", [])
    if (not isinstance(notes, list) or len(notes) > 20
            or any(not isinstance(item, str) or len(item) > 300 for item in notes)):
        raise UpdateError("Catalog notes must be a short list of strings.")
    return {
        "version": version, "previous_version": previous, "release_id": release_id,
        "released_on": str(data["released_on"]), "artifact_url": url,
        "artifact_filename": filename, "artifact_sha256": checksum.upper(),
        "artifact_size": size, "manifest_sha256": manifest_sha.upper(),
        "notes": [str(item) for item in notes],
    }


def parse_catalog(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict):
        raise UpdateError("Update catalog root must be a JSON object.")
    if data.get("schema") != CATALOG_SCHEMA:
        raise UpdateError("Unsupported update catalog schema.")
    if data.get("product_id") != PRODUCT_ID:
        raise UpdateError("Update catalog product ID does not match this application.")
    releases = data.get("releases")
    if not isinstance(releases, list) or not releases:
        raise UpdateError("Update catalog has no releases.")
    parsed = [parse_release(item) for item in releases]
    seen: set[str] = set()
    for release in parsed:
        if release["version"] in seen:
            raise UpdateError("Update catalog contains duplicate versions.")
        seen.add(release["version"])
    return sorted(parsed, key=lambda item: parse_version(item["version"]), reverse=True)


def load_catalog(force: bool = False) -> list[dict[str, Any]]:
    url = os.environ.get("NEONCLIPPING_UPDATE_CATALOG_URL", "").strip()
    if not url:
        raise UpdateError("No update catalog is configured.")
    validate_update_url(url)
    cached = _catalog_cache
    if (not force and cached["data"] is not None and cached["url"] == url
            and time.time() - cached["at"] < CATALOG_CACHE_SECONDS):
        return cached["data"]
    with _open_url(url, timeout=10) as response:
        status_code = getattr(response, "status", None) or response.getcode()
        if status_code != 200:
            raise UpdateError(f"Update catalog request failed with HTTP {status_code}.")
        raw = response.read(MAX_CATALOG_BYTES + 1)
    if len(raw) > MAX_CATALOG_BYTES:
        raise UpdateError("Update catalog is too large.")
    pinned = os.environ.get("NEONCLIPPING_UPDATE_CATALOG_SHA256", "").strip()
    if pinned:
        if not SHA256_PATTERN.fullmatch(pinned):
            raise UpdateError("Pinned catalog SHA-256 is invalid.")
        if sha256_bytes(raw) != pinned.upper():
            raise UpdateError("Update catalog checksum does not match the pinned value.")
    elif not _is_loopback(urlparse(url).hostname or ""):
        raise UpdateError("A pinned catalog SHA-256 is required for non-loopback catalogs.")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError("Update catalog is not valid UTF-8 JSON.") from exc
    releases = parse_catalog(data)
    _catalog_cache.update(url=url, data=releases, at=time.time())
    return releases


def _select_release(releases: list[dict[str, Any]], installed: str) -> dict[str, Any] | None:
    for release in releases:
        if is_newer(installed, release["version"]):
            return release
    return None


# --------------------------------------------------------------------------
# Endpoint-compatible API


def status(root: Path, busy: bool = False) -> dict[str, Any]:
    root = Path(root)
    installed = current(root)
    releases: list[dict[str, Any]] = []
    catalog_error = ""
    try:
        releases = load_catalog()
    except Exception as exc:  # offline, not configured, blocked: show no update
        catalog_error = str(exc)[:300]
    latest = releases[0]["version"] if releases else ""
    release = _select_release(releases, installed) if releases and not catalog_error else None
    checkout = is_checkout(root)
    result: dict[str, Any] = dict(_state)
    result.update({
        "current": installed,
        "latest": latest,
        "available": bool(release) and not checkout,
        "can_update": not checkout and not catalog_error and not is_legacy_version(root),
        "checkout": checkout,
        "legacy_version": is_legacy_version(root),
        "busy": bool(busy),
        "catalog_configured": bool(os.environ.get("NEONCLIPPING_UPDATE_CATALOG_URL", "").strip()),
        "catalog_error": catalog_error,
        "notes": release["notes"] if release else [],
        "target_version": release["version"] if release else result.get("target_version", ""),
        "release_id": release["release_id"] if release else result.get("release_id", ""),
    })
    # A restarted application has fresh in-memory state. The updater's status
    # file keeps download progress visible, and the helper's state file carries
    # the final install/rollback outcome into the restarted application.
    for persisted in (_read_status(root), _read_json_file(_helper_status_path(root))):
        for key in ("phase", "stage", "error", "running", "done", "progress",
                    "bytes_downloaded", "bytes_total", "target_version", "cancelable"):
            if key in persisted:
                result[key] = persisted[key]
        helper_status = persisted.get("status", "")
        if helper_status in ("updated", "rolled_back", "recovered", "state_recovered",
                             "failed_update_recovered", "no_recovery_needed"):
            result["done"] = True
            result["running"] = False
            result["cancelable"] = False
            if "stage" not in persisted:
                result["stage"] = "The update state is ready."
    result["cancelable"] = bool(result.get("cancelable")) and bool(result.get("running"))
    return result


def cancel() -> tuple[bool, str]:
    """Request cancellation. Accepted only before installation starts."""
    with _lock:
        if not _state["running"]:
            return False, "No update is running."
        if _state["phase"] not in CANCELLABLE_PHASES:
            return False, "The download has finished; cancellation is no longer available."
        _state["cancel_requested"] = True
        _state["cancelable"] = False
        _cancel_event.set()
    try:
        flag = cancel_flag_path(Path(os.environ.get("NEONCLIPPING_UPDATE_ROOT", "")))
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.write_text("1\n", encoding="utf-8", newline="\n")
    except Exception:
        pass
    _set(stage="Cancelling the update...", phase="cancelling")
    return True, "Cancelling the update..."


def apply(root: Path, busy_fn) -> tuple[bool, str]:
    """Start a staged update in the background. Returns (ok, message)."""
    root = Path(root).resolve()
    os.environ["NEONCLIPPING_UPDATE_ROOT"] = os.fspath(root)
    if is_checkout(root):
        return False, "This is a git checkout. Update it with git pull."
    if is_legacy_version(root):
        return False, "This installation uses an old version identifier. Reinstall from the current release first."
    with _lock:
        if _state["running"]:
            return False, "An update is already running."
        try:
            if busy_fn():
                return False, "Finish or stop the running clip jobs first, then update."
        except Exception:
            return False, "The application is busy; try again after the current job finishes."
        try:
            releases = load_catalog(force=True)
        except Exception as exc:
            return False, str(exc)[:300]
        installed = current(root)
        release = _select_release(releases, installed)
        if not release:
            return False, "You already have the newest version."
        if not (Path(root) / "update_helper.py").is_file():
            return False, "The update helper is missing. Reinstall this release first."
        _cancel_event.clear()
        _state.update({
            "running": True, "done": False, "error": "", "phase": "checking",
            "stage": "Checking the release...", "progress": 0, "bytes_downloaded": 0,
            "bytes_total": release["artifact_size"], "cancelable": True,
            "cancel_requested": False, "target_version": release["version"],
            "release_id": release["release_id"], "current_version": installed,
        })
        _state["updated_at"] = time.time()
        # Clear stale cancellation and helper state from an earlier update so a
        # new run cannot be cancelled before it starts or report an old outcome.
        for stale in (cancel_flag_path(root), _helper_status_path(root)):
            try:
                stale.unlink(missing_ok=True)
            except Exception:
                pass
        _write_status(root)

    threading.Thread(target=_work, args=(root, release), name="secretclipping-updater", daemon=True).start()
    return True, "Downloading the update..."


def _cancel_requested(root: Path) -> bool:
    if _cancel_event.is_set():
        return True
    try:
        return cancel_flag_path(root).is_file()
    except Exception:
        return False


def _progress(root: Path, downloaded: int, total: int, stage: str, phase: str) -> None:
    percent = int(min(100, max(0, downloaded * 100 / total))) if total else 0
    _set(stage=stage, phase=phase, progress=percent,
         bytes_downloaded=downloaded, bytes_total=total)
    _write_status(root)


def _acquire_process_lock(target: Path) -> Any:
    """Create an exclusive-on-Windows lock file held by the app process."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                             ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                             ctypes.c_void_p]
            kernel32.CreateFileW.restype = ctypes.c_void_p
            handle = kernel32.CreateFileW(os.fspath(target), 0x40000000, 0, None, 2, 0x80, None)
            invalid = ctypes.c_void_p(-1).value
            if not handle or handle == invalid:
                raise UpdateError("Could not create the parent ownership lock.")
            return handle
        except UpdateError:
            raise
        except Exception:
            pass
    handle = _long_path(target).open("a+b")
    try:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        handle.close()
        raise UpdateError("Another update is already using this work root.")
    return handle


def _existing_directory(path: Path) -> Path:
    candidate = path if path.is_dir() else path.parent
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _check_free_space(root: Path, destination: Path, required: int) -> None:
    """Fail before any write when disk space is insufficient."""
    margin = max(64 * 1024 * 1024, required // 10)
    needed = required + margin
    targets = (("update work root", _existing_directory(root)),
               ("download destination", _existing_directory(destination.parent)))
    for label, target in targets:
        try:
            free = shutil.disk_usage(target).free
        except OSError as exc:
            raise UpdateError(f"Cannot check free disk space for {label}: {exc}.") from exc
        if free < needed:
            raise UpdateError(
                f"Not enough free disk space for {label}: {free} bytes free, "
                f"{needed} bytes required."
            )


def _download(root: Path, release: dict[str, Any], destination: Path) -> int:
    total = release["artifact_size"]
    _check_free_space(root, destination, total)
    part = destination.with_name(destination.name + ".part")
    if part.exists():
        part.unlink()
    digest = hashlib.sha256()
    written = 0
    _progress(root, 0, total, "Downloading the update...", "downloading")
    with _open_url(release["artifact_url"], timeout=60) as response:
        code = getattr(response, "status", None) or response.getcode()
        if code != 200:
            raise UpdateError(f"Download failed with HTTP {code}.")
        declared = response.headers.get("Content-Length")
        if declared is not None:
            try:
                declared_int = int(declared)
            except (TypeError, ValueError) as exc:
                raise UpdateError("Download response has an invalid Content-Length.") from exc
            if declared_int != total:
                raise UpdateError("Download size does not match the catalog.")
        with _long_path(part).open("wb") as output:
            while True:
                if _cancel_requested(root):
                    raise UpdateError("Update cancelled by the user.")
                block = response.read(DOWNLOAD_BLOCK)
                if not block:
                    break
                written += len(block)
                if written > total:
                    raise UpdateError("Download exceeds the catalog size.")
                digest.update(block)
                output.write(block)
                _progress(root, written, total, "Downloading the update...", "downloading")
    if _cancel_requested(root):
        raise UpdateError("Update cancelled by the user.")
    if written != total:
        raise UpdateError(f"Incomplete download: expected {total} bytes, got {written}.")
    if digest.hexdigest().upper() != release["artifact_sha256"]:
        raise UpdateError("Download SHA-256 does not match the catalog.")
    if not zipfile.is_zipfile(_long_path(part)):
        raise UpdateError("Downloaded file is not a readable ZIP archive.")
    os.replace(part, destination)
    return written


def _launch_command(root: Path) -> tuple[list[str], str]:
    """Return the original launcher command and working directory for restart.

    Operator-supplied JSON wins. Otherwise a portable or script-installed
    launcher is preferred so its writable-storage environment, port and
    ownership checks
    are preserved. Bare ``python app.py`` is a development/test fallback only.
    """
    override = os.environ.get("NEONCLIPPING_UPDATE_LAUNCH_ARGV", "").strip()
    if override:
        try:
            argv = json.loads(override)
        except json.JSONDecodeError as exc:
            raise UpdateError("NEONCLIPPING_UPDATE_LAUNCH_ARGV is not valid JSON.") from exc
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise UpdateError("NEONCLIPPING_UPDATE_LAUNCH_ARGV must be a JSON array of strings.")
        cwd = os.environ.get("NEONCLIPPING_UPDATE_LAUNCH_CWD", os.fspath(root))
        return argv, cwd

    install = root.parent
    launcher_names = ("Start SecretClipping.bat", "Start-NeonClipping.bat")
    for name in launcher_names:
        launcher = install / name
        if launcher.is_file():
            comspec = os.environ.get("COMSPEC", "cmd.exe")
            return [comspec, "/d", "/c", f'start "" "{launcher}"'], os.fspath(install)
    return [sys.executable, os.fspath(root / "app.py")], os.fspath(root)


def _start_helper(root: Path, work: Path, release: dict[str, Any], archive: Path) -> subprocess.Popen:
    helper_dir = ensure_within(work, work / "helper", "Helper directory")
    helper_dir.mkdir(parents=True, exist_ok=True)
    helper_path = helper_dir / "update_helper.py"
    shutil.copy2(_long_path(root / "update_helper.py"), _long_path(helper_path))
    log_path = work / "helper.log"
    launch_argv, launch_cwd = _launch_command(root)
    ensure_writable_path(Path(launch_cwd), "Launch working directory")
    job = {
        "schema": "secretclipping-update-job/1",
        "product_id": PRODUCT_ID,
        "root": os.fspath(root),
        "work_root": os.fspath(work),
        "target_version": release["version"],
        "previous_version": release["previous_version"],
        "release_id": release["release_id"],
        "manifest_sha256": release["manifest_sha256"],
        "archive_path": os.fspath(archive),
        "archive_sha256": release["artifact_sha256"],
        "archive_size_bytes": release["artifact_size"],
        "parent_pid": os.getpid(),
        "parent_lock": os.fspath(work / "parent.lock"),
        "cancel_file": os.fspath(cancel_flag_path(root)),
        "health_port": int(os.environ.get("NEONCLIPPING_PORT", "8770")),
        "launch_argv": launch_argv,
        "launch_cwd": launch_cwd,
        "created_utc": utc_now(),
    }
    job_path = work / "job.json"
    write_json(job_path, job)
    global _parent_lock_handle
    _parent_lock_handle = _acquire_process_lock(work / "parent.lock")
    command = [sys.executable, os.fspath(helper_path), "--install", "--job", os.fspath(job_path)]
    flags = 0
    if sys.platform == "win32":
        flags = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    log_fd = os.open(os.fspath(_long_path(log_path)), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        return subprocess.Popen(
            command, cwd=os.fspath(work), stdin=subprocess.DEVNULL,
            stdout=log_fd, stderr=subprocess.STDOUT, creationflags=flags,
            start_new_session=(sys.platform != "win32"),
        )
    finally:
        os.close(log_fd)


def _work(root: Path, release: dict[str, Any]) -> None:
    global _parent_lock_handle
    work = None
    try:
        work = ensure_writable_path(work_root(root), "Work root")
        ensure_disjoint(root, work, "Work root")
        work.mkdir(parents=True, exist_ok=True)
        if _cancel_requested(root):
            raise UpdateError("Update cancelled by the user.")
        archive = ensure_within(work, work / release["artifact_filename"], "Archive destination")
        _download(root, release, archive)
        _progress(root, release["artifact_size"], release["artifact_size"],
                  "Verifying the update package...", "verifying")
        if _cancel_requested(root):
            raise UpdateError("Update cancelled by the user.")
        time.sleep(0.05)  # keeps progress visible for local/test downloads
        if os.environ.get("NEONCLIPPING_UPDATE_NO_HELPER") == "1":
            # Integration-test hook: stop after verification so the test can
            # invoke the real helper CLI with a controlled job file.
            _set(stage="Update package verified; helper is ready.", phase="verified",
                 progress=100, running=False, cancelable=False)
            _write_status(root)
            return
        helper = _start_helper(root, work, release, archive)
        _set(stage="Waiting for the application to close before installing...",
             phase="waiting_for_restart", progress=100, running=False)
        _write_status(root)
        if os.environ.get("NEONCLIPPING_UPDATE_TEST_NO_EXIT") != "1":
            time.sleep(0.6)
            try:
                helper.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            os._exit(0)
    except Exception as exc:
        message = str(exc)[:400]
        cancelled = "cancelled" in message.lower()
        _set(running=False, done=False, error="" if cancelled else message,
             stage="Update cancelled." if cancelled else "The update failed.",
             phase="cancelled" if cancelled else "failed", cancelable=False,
             progress=0)
        _write_status(root)
        if work is not None:
            for leftover in work.glob("*.part"):
                try:
                    leftover.unlink()
                except OSError:
                    pass
        if _parent_lock_handle is not None:
            try:
                if sys.platform == "win32":
                    ctypes.windll.kernel32.CloseHandle(_parent_lock_handle)
                else:
                    _parent_lock_handle.close()
            except Exception:
                pass
            _parent_lock_handle = None


def rollback(root: Path) -> tuple[bool, str]:
    """Run the standalone helper's explicit rollback path."""
    return _run_helper_action(root, "--rollback")


def recover(root: Path) -> tuple[bool, str]:
    """Run the standalone helper's recovery check."""
    return _run_helper_action(root, "--recover")


def _run_helper_action(root: Path, action: str) -> tuple[bool, str]:
    root = Path(root).resolve()
    job_path = work_root(root) / "job.json"
    if not job_path.is_file():
        return False, "No update job is available for this installation."
    helper = work_root(root) / "helper" / "update_helper.py"
    if not helper.is_file():
        helper = root / "update_helper.py"
    try:
        result = subprocess.run([sys.executable, os.fspath(helper), action, "--job", os.fspath(job_path)],
                                capture_output=True, text=True, timeout=900, cwd=os.fspath(work_root(root)))
    except Exception as exc:
        return False, f"Helper could not be started: {exc}"[:300]
    if result.returncode != 0:
        return False, (result.stderr or result.stdout or "Helper reported a failure.").strip()[-300:]
    return True, (result.stdout or "Action completed.").strip()[-300:]
