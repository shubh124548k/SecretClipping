"""Standalone Windows-safe update helper for SecretClipping (draft).

This process is copied outside the replaceable application tree before an
update starts. It waits for its owning parent PID to exit, re-verifies the
archive, manifest and every file hash, creates a verified backup outside the
app tree, swaps an adjacent ``app.new_<token>`` / ``app.old_<token>`` pair,
checks health after restart and rolls back on any failure.

CLI:
    python update_helper.py --install --job <job.json>
    python update_helper.py --rollback --job <job.json>
    python update_helper.py --recover --job <job.json>

No admin elevation, no Ollama or NVIDIA handling, no dependency downloads and
no external network access are used. Paths must be existing writable folders;
no particular drive letter or folder name is required.
All messages and log text are English.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import unquote

PRODUCT_ID = "SecretClipping"
JOB_SCHEMA = "secretclipping-update-job/1"
MANIFEST_SCHEMA = "secretclipping-update-manifest/1"
ARCHIVE_PREFIX = "SC/"
DEFAULT_PRESERVE = ("data", "models", ".venv", "venv", "cache", "__pycache__",
                    ".update-backup", ".git", "version.json")
MAX_ENTRIES = 100000
MAX_UNCOMPRESSED = 2 * 1024 * 1024 * 1024
MAX_RATIO = 500
RETRY_SECONDS = 20


class HelperError(RuntimeError):
    """A safe, user-facing helper failure."""


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def long_path(path: Path) -> Path:
    text = os.fspath(path)
    return Path(text if text.startswith("\\\\?\\") else "\\\\?\\" + os.path.abspath(text))


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with long_path(path).open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest().upper()


def read_json(path: Path) -> Any:
    return json.loads(long_path(path).read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    target = long_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp." + uuid.uuid4().hex[:8])
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                         encoding="utf-8", newline="\n")
    os.replace(temporary, target)


def normalize(path: Path) -> Path:
    """Resolve and strip the Windows long-path prefix for ownership comparisons."""
    resolved = Path(path).resolve()
    text = os.fspath(resolved)
    if text.startswith("\\\\?\\"):
        text = text[4:]
    return Path(text)


def ensure_writable_path(path: Path, label: str) -> Path:
    resolved = normalize(path)
    if not resolved.is_dir():
        raise HelperError(f"{label} is not a directory: {resolved}")
    probe = resolved / f".sc-write-{uuid.uuid4().hex}"
    try:
        probe.write_bytes(b"")
    except OSError as exc:
        raise HelperError(f"{label} is not writable: {resolved}") from exc
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
    return resolved


def ensure_within(root: Path, candidate: Path, label: str) -> Path:
    base = normalize(root)
    target = normalize(candidate)
    if target != base and base not in target.parents:
        raise HelperError(f"{label} is outside the owned update root: {target}")
    return target


def ensure_disjoint(first: Path, second: Path, label: str) -> None:
    a, b = normalize(first), normalize(second)
    if a == b or a in b.parents or b in a.parents:
        raise HelperError(f"{label} must be disjoint from the application tree.")


def safe_remove(path: Path, allowed_root: Path) -> None:
    target = ensure_within(allowed_root, path, "Cleanup target")
    if target == normalize(allowed_root):
        raise HelperError("Refusing to remove an owned root.")
    target = long_path(target)
    if not target.exists():
        return
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()


def list_files(root: Path) -> list[str]:
    base = long_path(root)
    if not base.is_dir():
        return []
    result: list[str] = []
    for current, dirs, files in os.walk(os.fspath(base)):
        dirs[:] = [name for name in dirs if name != "__pycache__"]
        relative = Path(current[len(os.fspath(base)) + 1:] if current != os.fspath(base) else "")
        for name in files:
            if name.endswith(".pyc"):
                continue
            rel = (relative / name).as_posix() if relative != Path(".") else name
            result.append(rel.replace("\\", "/"))
    return sorted(result)


def hash_tree(root: Path) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for rel in list_files(root):
        path = root / rel.replace("/", os.sep)
        result[rel] = {"size": long_path(path).stat().st_size, "sha256": sha256_file(path)}
    return result


def snapshot_digest(snapshot: dict[str, dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(snapshot):
        digest.update(f"{rel}|{snapshot[rel]['size']}|{snapshot[rel]['sha256']}\n".encode("utf-8"))
    return digest.hexdigest().upper()


def process_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            handle = kernel32.OpenProcess(0x1000, 0, pid)
            if handle:
                code = ctypes.c_uint32(259)
                queried = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
                kernel32.CloseHandle(handle)
                # 259 is STILL_ACTIVE. A held Popen handle keeps the process
                # object queryable after exit, so the exit code is authoritative.
                return not queried or code.value == 259
            return kernel32.GetLastError() == 5
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def parent_lock_released(path: Path | None) -> bool:
    """Return True when the parent's exclusive handle has been released."""
    if not path:
        return True
    candidate = long_path(path)
    if not candidate.exists() or candidate.is_dir():
        return True
    if sys.platform == "win32":
        try:
            kernel32 = ctypes.windll.kernel32
            kernel32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                             ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                             ctypes.c_void_p]
            kernel32.CreateFileW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel32.CreateFileW(os.fspath(path), 0x80000000, 0, None, 3, 0x80, None)
            invalid = ctypes.c_void_p(-1).value
            if not handle or handle == invalid:
                return False
            kernel32.CloseHandle(handle)
            return True
        except Exception:
            return not process_alive(-1)
    if not path.is_file():
        return False
    try:
        import fcntl
        with path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
    except Exception:
        return False


def wait_for_parent_exit(job: dict[str, Any], state_path: Path) -> None:
    pid = job.get("parent_pid")
    raw_lock = job.get("parent_lock")
    lock = Path(raw_lock) if raw_lock else None
    timeout = int(job.get("parent_wait_seconds", 300))
    deadline = time.time() + timeout
    update_state(state_path, phase="waiting_for_shutdown", stage="Waiting for the application to close...")
    while time.time() < deadline:
        if not process_alive(pid) and (not lock or parent_lock_released(lock)):
            update_state(state_path, phase="shutdown_confirmed", stage="Application shutdown confirmed.")
            return
        time.sleep(0.25)
    raise HelperError("The owning application did not exit before the update deadline.")


def update_state(state_path: Path, **changes: Any) -> dict[str, Any]:
    state: dict[str, Any] = {}
    try:
        state = read_json(state_path)
    except Exception:
        state = {}
    state.update(changes)
    state["utc"] = utc_now()
    write_json(state_path, state)
    return state


def load_job(path: Path) -> tuple[dict[str, Any], Path]:
    job = read_json(Path(path))
    if not isinstance(job, dict) or job.get("schema") != JOB_SCHEMA:
        raise HelperError("Unsupported update job schema.")
    if job.get("product_id") != PRODUCT_ID:
        raise HelperError("Update job product ID does not match this application.")
    root = ensure_writable_path(Path(job["root"]), "Application root")
    work = ensure_writable_path(Path(job["work_root"]), "Update work root")
    ensure_disjoint(root, work, "Update work root")
    if not root.is_dir():
        raise HelperError("Application root does not exist.")
    return job, work


def _safe_entry_name(name: str) -> str | None:
    if not name or name.startswith("/") or name.startswith("\\"):
        return "absolute archive path"
    if "\\" in name:
        return "backslash separator in archive path"
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        return "control character in archive path"
    first = name.split("/", 1)[0]
    if ":" in first:
        return "drive-like archive path"
    if any(part in ("..", ".") for part in name.split("/")):
        return "traversal component in archive path"
    if not name.startswith(ARCHIVE_PREFIX):
        return "entry outside the required archive prefix"
    if first.upper() in {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                         *(f"LPT{i}" for i in range(1, 10))}:
        return "reserved Windows name in archive path"
    return None


def _check_free_space(root: Path, work: Path, required: int) -> None:
    """Fail before extraction when either B: volume is too full."""
    margin = max(64 * 1024 * 1024, required // 10)
    needed = required + margin
    for label, target in (("application root", root), ("update work root", work)):
        try:
            free = shutil.disk_usage(target).free
        except OSError as exc:
            raise HelperError(f"Cannot check free disk space for {label}: {exc}.") from exc
        if free < needed:
            raise HelperError(
                f"Not enough free disk space for {label}: {free} bytes free, "
                f"{needed} bytes required."
            )


def verify_and_extract(job: dict[str, Any], work: Path, state_path: Path) -> tuple[Path, dict[str, Any]]:
    archive = ensure_within(work, Path(job["archive_path"]), "Archive")
    if not long_path(archive).is_file():
        raise HelperError("Update archive is missing.")
    size = long_path(archive).stat().st_size
    if size != int(job["archive_size_bytes"]):
        raise HelperError("Archive size does not match the job metadata.")
    if sha256_file(archive) != str(job["archive_sha256"]).upper():
        raise HelperError("Archive SHA-256 does not match the job metadata.")
    update_state(state_path, phase="verifying", stage="Verifying the update archive...")

    with zipfile.ZipFile(long_path(archive), "r") as zf:
        names = zf.namelist()
        if len(names) > MAX_ENTRIES:
            raise HelperError("Archive contains too many entries.")
        manifest_name = ARCHIVE_PREFIX + "manifest.json"
        if names.count(manifest_name) != 1:
            raise HelperError("Archive must contain exactly one manifest.json.")
        manifest_bytes = zf.read(manifest_name)
        if hashlib.sha256(manifest_bytes).hexdigest().upper() != str(job["manifest_sha256"]).upper():
            raise HelperError("Manifest SHA-256 does not match the job metadata.")
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HelperError("Update manifest is not valid UTF-8 JSON.") from exc
        if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
            raise HelperError("Unsupported update manifest schema.")
        if manifest.get("product_id") != PRODUCT_ID:
            raise HelperError("Update manifest product ID does not match this application.")
        if manifest.get("version") != job["target_version"]:
            raise HelperError("Update manifest version does not match the requested version.")
        entries = manifest.get("files")
        if not isinstance(entries, list) or not entries:
            raise HelperError("Update manifest has no file list.")
        expected: dict[str, dict[str, Any]] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise HelperError("Update manifest contains an invalid file entry.")
            rel = entry["path"].replace("\\", "/")
            reason = _safe_entry_name(ARCHIVE_PREFIX + rel)
            if reason:
                raise HelperError("Unsafe manifest path: " + reason)
            if rel in expected:
                raise HelperError("Duplicate manifest file entry.")
            sha = str(entry.get("sha256", ""))
            size_value = entry.get("size")
            if len(sha) != 64 or any(char not in "0123456789abcdefABCDEF" for char in sha):
                raise HelperError("Manifest file SHA-256 is invalid.")
            if isinstance(size_value, bool) or not isinstance(size_value, int) or size_value < 0:
                raise HelperError("Manifest file size is invalid.")
            expected[rel] = {"sha256": sha.upper(), "size": size_value}
        required = (ARCHIVE_PREFIX + "app.py", ARCHIVE_PREFIX + "index.html")
        missing_required = [name for name in required if name not in names]
        if missing_required:
            raise HelperError("Archive is missing required application files.")
        archive_files = {name[len(ARCHIVE_PREFIX):] for name in names if not name.endswith("/")}
        archive_files.discard("manifest.json")
        if archive_files != set(expected):
            raise HelperError("Archive contents do not match the manifest file list.")
        seen: set[str] = set()
        total = 0
        for info in zf.infolist():
            name = info.filename
            reason = _safe_entry_name(name)
            if reason:
                raise HelperError("Unsafe archive path: " + reason)
            if name in seen:
                raise HelperError("Duplicate archive entry.")
            seen.add(name)
            if info.flag_bits & 0x1:
                raise HelperError("Encrypted archive entries are not supported.")
            mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(mode)
            if file_type and file_type not in (stat.S_IFREG, stat.S_IFDIR):
                raise HelperError("Unsupported archive entry type.")
            total += info.file_size
            if info.compress_size and info.file_size > info.compress_size * MAX_RATIO:
                raise HelperError("Archive compression ratio is too high.")
        if total > MAX_UNCOMPRESSED:
            raise HelperError("Archive uncompressed size exceeds the limit.")
        bad = zf.testzip()
        if bad is not None:
            raise HelperError("Archive CRC check failed for " + bad + ".")
        for rel, meta in expected.items():
            payload = zf.read(ARCHIVE_PREFIX + rel)
            if len(payload) != meta["size"]:
                raise HelperError("Archive file size mismatch: " + rel)
            if hashlib.sha256(payload).hexdigest().upper() != meta["sha256"]:
                raise HelperError("Archive file hash mismatch: " + rel)

    application_root = ensure_writable_path(Path(job["root"]), "Application root")
    _check_free_space(application_root, work, total)
    token = uuid.uuid4().hex[:12]
    extract_root = ensure_within(work, work / "extract" / token, "Extraction directory")
    if long_path(extract_root).exists():
        raise HelperError("Extraction directory already exists.")
    long_path(extract_root).mkdir(parents=True)
    try:
        with zipfile.ZipFile(long_path(archive), "r") as zf:
            for info in zf.infolist():
                rel = info.filename[len(ARCHIVE_PREFIX):]
                if not rel or info.filename.endswith("/") or rel == "manifest.json":
                    continue
                target = ensure_within(extract_root, extract_root / rel.replace("/", os.sep), "Extraction target")
                long_path(target).parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as source, long_path(target).open("wb") as output:
                    shutil.copyfileobj(source, output, 1024 * 1024)
        actual = hash_tree(extract_root)
        if actual != expected:
            raise HelperError("Extracted files do not match the manifest after extraction.")
    except Exception:
        safe_remove(extract_root, work)
        raise
    update_state(state_path, phase="verified", stage="Update package verified.",
                 version=manifest["version"])
    return extract_root, manifest


def preserved_names(manifest: dict[str, Any]) -> list[str]:
    raw = manifest.get("preserve", list(DEFAULT_PRESERVE))
    if not isinstance(raw, list):
        raise HelperError("Update manifest preserve list is invalid.")
    names: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item or "/" in item or "\\" in item or item in (".", ".."):
            raise HelperError("Update manifest preserve list contains an unsafe entry.")
        if item not in names:
            names.append(item)
    return names


def user_snapshot(root: Path, preserve: list[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name in preserve:
        path = root / name
        if long_path(path).is_dir():
            for rel, meta in hash_tree(path).items():
                result[f"{name}/{rel}"] = meta
        elif long_path(path).is_file():
            result[name] = {"size": long_path(path).stat().st_size, "sha256": sha256_file(path)}
    return result


def create_backup(root: Path, work: Path, version: str, manifest: dict[str, Any],
                  state_path: Path) -> tuple[Path, dict[str, Any]]:
    update_state(state_path, phase="backing_up", stage="Creating a verified backup...")
    name = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "__" + uuid.uuid4().hex[:8]
    backup = ensure_within(work, work / "backups" / version / name, "Backup directory")
    if long_path(backup).exists():
        raise HelperError("Backup directory already exists.")
    long_path(backup).parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(long_path(root), long_path(backup / "app"))
        app_snapshot = hash_tree(backup / "app")
        expected = {entry["path"]: {"size": entry["size"], "sha256": entry["sha256"].upper()}
                    for entry in manifest["files"]}
        for rel, meta in expected.items():
            if app_snapshot.get(rel) != meta:
                raise HelperError("Backup application file does not match: " + rel)
        users = user_snapshot(backup / "app", preserved_names(manifest))
        original_users = user_snapshot(root, preserved_names(manifest))
        if users != original_users:
            raise HelperError("Backup user data does not match the live user data.")
        info = {
            "status": "complete", "version": version, "created_utc": utc_now(),
            "app_files": app_snapshot, "user_data": users,
            "user_data_digest": snapshot_digest(users),
            "preserve": preserved_names(manifest),
        }
        write_json(backup / "backup_info.json", info)
    except Exception:
        safe_remove(backup, work)
        raise
    update_state(state_path, backup_path=os.fspath(backup), backup_version=version)
    return backup, info


def latest_backup(work: Path) -> Path:
    base = ensure_within(work, work / "backups", "Backup root")
    if not long_path(base).is_dir():
        raise HelperError("No backups are available for this installation.")
    candidates = sorted((item for item in long_path(base).iterdir() if item.is_dir()),
                        key=lambda item: item.name, reverse=True)
    for candidate in candidates:
        try:
            info = read_json(Path(os.fspath(candidate)) / "backup_info.json")
            if info.get("status") == "complete" and (Path(os.fspath(candidate)) / "app").is_dir():
                return Path(os.fspath(candidate))
        except Exception:
            continue
    raise HelperError("No complete backup is available for this installation.")


def verify_backup(backup: Path) -> dict[str, Any]:
    info = read_json(backup / "backup_info.json")
    if info.get("status") != "complete":
        raise HelperError("Backup record is not complete.")
    app_root = backup / "app"
    actual_app = hash_tree(app_root)
    expected_app = info.get("app_files", {})
    if actual_app != expected_app:
        raise HelperError("Backup application files failed verification.")
    actual_users = user_snapshot(app_root, info.get("preserve", list(DEFAULT_PRESERVE)))
    if actual_users != info.get("user_data", {}):
        raise HelperError("Backup user data failed verification.")
    if not long_path(app_root / "app.py").is_file():
        raise HelperError("Backup application is missing app.py.")
    return info


def rename_with_retry(source: Path, destination: Path, label: str) -> None:
    if long_path(destination).exists():
        raise HelperError("Swap target already exists: " + label)
    deadline = time.time() + RETRY_SECONDS
    last = ""
    while time.time() < deadline:
        try:
            os.rename(os.fspath(long_path(source)), os.fspath(long_path(destination)))
            return
        except OSError as exc:
            last = str(exc)
            time.sleep(0.25)
    raise HelperError(f"Could not rename {label}: {last}")


def restore_from_old(root: Path, new_path: Path, old_path: Path) -> None:
    active = long_path(root)
    if long_path(old_path).exists():
        if long_path(new_path).exists() and not active.exists():
            safe_remove(new_path, root.parent)
        if active.exists():
            safe_remove(active, root.parent)
        os.rename(os.fspath(long_path(old_path)), os.fspath(active))
    elif long_path(new_path).exists() and not active.exists():
        os.rename(os.fspath(long_path(new_path)), os.fspath(active))
    elif long_path(new_path).exists():
        safe_remove(new_path, root.parent)


def install(job: dict[str, Any], work: Path, state_path: Path) -> dict[str, Any]:
    root = ensure_writable_path(Path(job["root"]), "Application root")
    extract_root, manifest = verify_and_extract(job, work, state_path)
    version = str(job["target_version"])
    wait_for_parent_exit(job, state_path)
    backup, backup_info = create_backup(root, work, version, manifest, state_path)
    token = uuid.uuid4().hex[:10]
    new_path = ensure_writable_path(root.parent / f"{root.name}.new_{token}", "Candidate application directory")
    old_path = ensure_writable_path(root.parent / f"{root.name}.old_{token}", "Previous application directory")
    preserve = preserved_names(manifest)
    users_before = user_snapshot(root, preserve)
    expected_app = {entry["path"]: {"size": entry["size"], "sha256": entry["sha256"].upper()}
                    for entry in manifest["files"]}
    update_state(state_path, phase="staging", stage="Preparing the new application files...",
                 status="updating", target_version=version)
    try:
        safe_remove(new_path, root.parent)
        safe_remove(old_path, root.parent)
        shutil.copytree(long_path(extract_root), long_path(new_path))
        for name in preserve:
            source = root / name
            target = new_path / name
            if long_path(target).exists():
                continue
            if long_path(source).is_dir():
                shutil.copytree(long_path(source), long_path(target))
            elif long_path(source).is_file():
                long_path(target).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(long_path(source), long_path(target))
        candidate_app = hash_tree(new_path)
        for rel, meta in expected_app.items():
            if candidate_app.get(rel) != meta:
                raise HelperError("Staged application file failed verification: " + rel)
        if user_snapshot(new_path, preserve) != users_before:
            raise HelperError("User data changed while staging the new application.")
        version_file = new_path / ".neon_version"
        long_path(version_file).parent.mkdir(parents=True, exist_ok=True)
        long_path(version_file).write_text(version + "\n", encoding="utf-8", newline="\n")

        update_state(state_path, phase="swapping", stage="Installing the new application files...")
        rename_with_retry(root, old_path, "previous application directory")
        try:
            rename_with_retry(new_path, root, "new application directory")
        except Exception:
            restore_from_old(root, new_path, old_path)
            raise

        installed_version = read_installed_version(root)
        if installed_version != version:
            raise HelperError("Installed version does not match the target version.")
        actual_app = hash_tree(root)
        for rel, meta in expected_app.items():
            if actual_app.get(rel) != meta:
                raise HelperError("Installed application file failed verification: " + rel)
        if user_snapshot(root, preserve) != users_before:
            raise HelperError("User data changed during installation.")

        if job.get("health_check", True):
            health_ok, health_error = start_and_check_health(job, root, version, state_path)
            if not health_ok:
                raise HelperError("Restart health check failed: " + health_error)

        safe_remove(old_path, root.parent)
        cleanup_temp_dirs(root, keep=())
        safe_remove(extract_root, work)
        state = update_state(state_path, phase="done", status="updated", running=False,
                             installed_version=version, target_version=version,
                             stage="Update installed successfully.", error="",
                             backup_path=os.fspath(backup))
        return {"status": "UPDATED", "version": version, "backup": str(backup), "state": state}
    except Exception as exc:
        message = str(exc)
        try:
            if long_path(old_path).exists() or long_path(new_path).exists():
                restore_from_old(root, new_path, old_path)
            current = read_installed_version(root)
            if current != job.get("previous_version") and long_path(backup / "app" / ".neon_version").is_file():
                perform_rollback(root, work, backup, state_path, "failed_update_recovered")
        except Exception as recovery_error:
            update_state(state_path, phase="failed", status="failed", error=message,
                         recovery_error=str(recovery_error), running=False)
            raise HelperError("Update failed and recovery was not completed: " + message) from recovery_error
        update_state(state_path, phase="failed", status="failed_update_recovered", error=message,
                     installed_version=read_installed_version(root), running=False,
                     stage="The update failed and the previous version was restored.")
        raise HelperError("Update failed; the previous version was restored: " + message)


def read_installed_version(root: Path) -> str:
    path = root / ".neon_version"
    try:
        return long_path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def start_and_check_health(job: dict[str, Any], root: Path, version: str,
                           state_path: Path) -> tuple[bool, str]:
    argv = job.get("launch_argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
        return False, "No valid launch command in the update job."
    flags = 0
    if sys.platform == "win32":
        flags = 0x00000008 | 0x00000200 | 0x08000000
    log = long_path(work_log_path(job)).open("ab")
    launch_cwd = str(job.get("launch_cwd") or root)
    try:
        subprocess.Popen(argv, cwd=launch_cwd, stdin=subprocess.DEVNULL, stdout=log,
                         stderr=subprocess.STDOUT, creationflags=flags,
                         start_new_session=(sys.platform != "win32"))
    except Exception as exc:
        return False, f"Application could not be restarted: {exc}"
    port = int(job.get("health_port", 8770))
    url = f"http://127.0.0.1:{port}/healthz"
    deadline = time.time() + int(job.get("health_timeout_seconds", 180))
    update_state(state_path, phase="health_check", stage="Checking the restarted application...")
    last = "Application did not become healthy."
    while time.time() < deadline:
        installed = read_installed_version(root)
        if installed != version:
            return False, "Restarted application reported the wrong version."
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(url, timeout=2) as response:
                if response.getcode() == 200:
                    payload = json.loads(response.read(4096).decode("utf-8"))
                    if payload.get("ok") is True:
                        return True, ""
                    last = "Health endpoint did not report ok."
        except Exception as exc:
            last = f"Health check pending: {type(exc).__name__}"
        time.sleep(0.5)
    return False, last


def work_log_path(job: dict[str, Any]) -> Path:
    return Path(job["work_root"]) / "restarted_app.log"


def cleanup_temp_dirs(root: Path, keep: tuple[Path, ...] = ()) -> list[str]:
    kept = {Path(item).resolve() for item in keep}
    cleaned: list[str] = []
    if not long_path(root.parent).is_dir():
        return cleaned
    prefix = root.name + ".new_"
    old_prefix = root.name + ".old_"
    for item in sorted(long_path(root.parent).iterdir(), key=lambda path: path.name):
        if item.is_dir() and (item.name.startswith(prefix) or item.name.startswith(old_prefix)):
            candidate = Path(os.fspath(item))
            if candidate.resolve() in kept:
                continue
            safe_remove(candidate, root.parent)
            cleaned.append(item.name)
    return cleaned


def perform_rollback(root: Path, work: Path, backup: Path, state_path: Path,
                     status: str) -> dict[str, Any]:
    info = verify_backup(backup)
    current = read_installed_version(root)
    token = uuid.uuid4().hex[:10]
    new_path = ensure_writable_path(root.parent / f"{root.name}.new_{token}", "Rollback candidate directory")
    old_path = ensure_writable_path(root.parent / f"{root.name}.old_{token}", "Failed application directory")
    update_state(state_path, phase="rolling_back", stage="Restoring the previous version...",
                 status="rolling_back", backup_path=os.fspath(backup))
    safe_remove(new_path, root.parent)
    safe_remove(old_path, root.parent)
    shutil.copytree(long_path(backup / "app"), long_path(new_path))
    try:
        if hash_tree(new_path) != info["app_files"]:
            raise HelperError("Rollback candidate does not match the backup.")
        if long_path(root).exists():
            rename_with_retry(root, old_path, "failed application directory")
        rename_with_retry(new_path, root, "restored application directory")
        if hash_tree(root) != info["app_files"]:
            raise HelperError("Restored application does not match the backup.")
        if user_snapshot(root, info.get("preserve", list(DEFAULT_PRESERVE))) != info["user_data"]:
            raise HelperError("User data changed during rollback.")
        safe_remove(old_path, root.parent)
    except Exception:
        restore_from_old(root, new_path, old_path)
        raise
    cleanup_temp_dirs(root, keep=())
    state = update_state(state_path, phase="done", status=status, running=False,
                         installed_version=info["version"], error="",
                         stage="Previous version restored.", restored_version=info["version"],
                         rolled_back_from=current)
    return {"status": status, "restored_version": info["version"], "state": state}


def rollback(job: dict[str, Any], work: Path, state_path: Path) -> dict[str, Any]:
    root = Path(job["root"]).resolve()
    state: dict[str, Any] = {}
    try:
        state = read_json(state_path)
    except Exception:
        pass
    backup = Path(state["backup_path"]) if state.get("backup_path") else latest_backup(work)
    return perform_rollback(root, work, backup, state_path, "rolled_back")


def recover(job: dict[str, Any], work: Path, state_path: Path) -> dict[str, Any]:
    root = Path(job["root"]).resolve()
    state: dict[str, Any] = {}
    try:
        state = read_json(state_path)
    except Exception:
        state = {}
    inconsistent = False
    try:
        version = read_installed_version(root)
        inconsistent = not long_path(root / "app.py").is_file() or not version
        if state.get("target_version") and version == state["target_version"] and state.get("status") == "updated":
            inconsistent = False
    except Exception:
        inconsistent = True
    needs = state.get("status") in ("updating", "failed", "rolling_back", "failed_update_recovered") or inconsistent
    cleaned = cleanup_temp_dirs(root)
    if not needs:
        update_state(state_path, phase="done", status="no_recovery_needed", running=False)
        return {"status": "no_recovery_needed", "cleaned": cleaned}
    if not inconsistent and state.get("status") in ("failed_update_recovered", "failed"):
        update_state(state_path, phase="done", status="recovered", running=False,
                     stage="Update state recovered; previous version is active.")
        return {"status": "state_recovered", "cleaned": cleaned}
    backup = Path(state["backup_path"]) if state.get("backup_path") else latest_backup(work)
    result = perform_rollback(root, work, backup, state_path, "recovered")
    result["cleaned"] = cleaned
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SecretClipping standalone update helper")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--install", action="store_true", help="Install the verified staged update")
    group.add_argument("--rollback", action="store_true", help="Restore the verified backup")
    group.add_argument("--recover", action="store_true", help="Recover an incomplete update")
    parser.add_argument("--job", required=True, help="Path to the update job JSON file")
    args = parser.parse_args(argv)
    job, work = load_job(Path(args.job))
    state_path = ensure_within(work, work / "helper_state.json", "Helper state path")
    update_state(state_path, running=True, error="", job=os.fspath(Path(args.job).resolve()))
    try:
        if args.install:
            result = install(job, work, state_path)
        elif args.rollback:
            result = rollback(job, work, state_path)
        else:
            result = recover(job, work, state_path)
        print(json.dumps({"ok": True, **result}, ensure_ascii=False))
        return 0
    except Exception as exc:
        message = str(exc)[:500]
        update_state(state_path, running=False, error=message, phase="failed",
                     stage="The update helper reported a failure.")
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
