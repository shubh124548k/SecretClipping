r"""Central storage policy for SecretClipping / NeonClipping.

The application may run from any writable Windows folder. Project code and the
bundled runtime are discovered from the actual installation directory; user
videos, exports, cache, temporary files, logs and models live under one
validated storage root.

Storage-root selection order:

1. ``NEONCLIPPING_STORAGE_ROOT`` (explicit runtime override).
2. A persisted user choice in ``NEONCLIPPING_STORAGE_CONFIG`` or, by default,
   ``%LOCALAPPDATA%\SecretClipping\storage-location.json``.
3. The extracted installation folder when it is writable.
4. A user-writable fallback under ``%LOCALAPPDATA%\SecretClipping\Data``.

Every managed path is resolved and checked against that storage root. A bad
override fails with a clear message; it never silently writes elsewhere and
never overwrites existing user files.

Import this module before ``compat``, ``ytdl`` and ``report`` so cache/temp
environment variables are in place before third-party libraries initialize.
"""
from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path

CONFIG_FILE = "storage-location.json"
APPDATA_FOLDER = "SecretClipping"


class StorageError(RuntimeError):
    """Raised when a configured storage path cannot be used safely."""


SOURCE_ROOT = Path(__file__).resolve().parent
INSTALL_ROOT = SOURCE_ROOT.parent if SOURCE_ROOT.name.lower() == "app" else SOURCE_ROOT


def _user_local_root() -> Path:
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        return Path(local).expanduser()
    return Path.home() / "AppData" / "Local"


def config_path() -> Path:
    """Return the JSON file that persists an explicit user storage choice."""
    override = os.environ.get("NEONCLIPPING_STORAGE_CONFIG", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return (_user_local_root() / APPDATA_FOLDER / CONFIG_FILE).resolve()


def default_storage_root() -> Path:
    """User-writable fallback for installations that are not writable."""
    return (_user_local_root() / APPDATA_FOLDER / "Data").resolve()


def _writable_directory(path: Path, label: str) -> Path:
    """Ensure ``path`` is an existing writable directory, without overwrites."""
    resolved = Path(path).expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise StorageError(f"{label} is not a directory: {resolved}")
    if not resolved.exists():
        try:
            resolved.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(
                f"{label} cannot be created: {resolved}. "
                "Choose a writable folder in SecretClipping settings."
            ) from exc
    probe = resolved / f".secretclipping-write-{uuid.uuid4().hex}"
    try:
        probe.write_bytes(b"")
    except OSError as exc:
        raise StorageError(
            f"{label} is not writable: {resolved}. "
            "Choose a writable folder or run the launcher from a writable location."
        ) from exc
    finally:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
    return resolved


def read_storage_config() -> Path | None:
    """Read the persisted storage choice, or return ``None`` for first run."""
    config = config_path()
    if not config.is_file():
        return None
    try:
        payload = json.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StorageError(
            f"Storage configuration is unreadable: {config}. "
            "Fix or delete that file, then restart SecretClipping."
        ) from exc
    if not isinstance(payload, dict):
        raise StorageError(f"Storage configuration must be a JSON object: {config}")
    value = payload.get("storage_root") or payload.get("path")
    if not isinstance(value, str) or not value.strip():
        raise StorageError(
            f"Storage configuration has no storage_root value: {config}. "
            "Fix or delete that file, then restart SecretClipping."
        )
    chosen = Path(value.strip()).expanduser()
    if not chosen.is_absolute():
        chosen = config.parent / chosen
    return chosen.resolve()


def resolve_storage_root() -> Path:
    """Choose and validate the user-visible storage root."""
    override = os.environ.get("NEONCLIPPING_STORAGE_ROOT", "").strip()
    if override:
        return _writable_directory(Path(override).expanduser(), "NEONCLIPPING_STORAGE_ROOT")

    configured = read_storage_config()
    if configured is not None:
        return _writable_directory(configured, "configured storage root")

    try:
        return _writable_directory(INSTALL_ROOT, "installation folder")
    except StorageError:
        return _writable_directory(default_storage_root(), "user storage fallback")


# Record the caller's explicit override before apply_environment() pins the
# same value back into the environment for child processes.
ENVIRONMENT_OVERRIDE = bool(os.environ.get("NEONCLIPPING_STORAGE_ROOT", "").strip())
STORAGE_ROOT = resolve_storage_root()
# Keep legacy names meaningful: all managed paths stay under the active
# storage root, while ROOT continues to identify the installed application
# files (index.html, static assets and updater payloads).
PROJECT_ROOT = STORAGE_ROOT
ROOT = SOURCE_ROOT


def validate_within_project(
    path: os.PathLike[str] | str, label: str, root: Path | None = None
) -> Path:
    """Resolve ``path`` and require it to be inside the active storage root."""
    base = Path(root).resolve() if root is not None else STORAGE_ROOT
    resolved = Path(path).expanduser().resolve()
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise StorageError(
            f"{label} must be inside {base}; got {resolved}. "
            "Choose a storage location that contains this file."
        ) from exc
    return resolved


def prepare_storage_root(path: os.PathLike[str] | str) -> Path:
    """Validate a user-selected storage root before persisting it."""
    candidate = Path(path).expanduser().resolve()
    if candidate == Path(candidate.anchor):
        raise StorageError(f"Choose a storage folder, not a drive root: {candidate}")
    return _writable_directory(candidate, "storage root")


def save_storage_root(path: os.PathLike[str] | str) -> tuple[Path, Path]:
    """Persist an explicit user storage choice and return (config, root)."""
    chosen = prepare_storage_root(path)
    config = config_path()
    config.parent.mkdir(parents=True, exist_ok=True)
    temporary = config.with_name(
        config.name + ".tmp." + uuid.uuid4().hex[:8]
    )
    try:
        temporary.write_text(
            json.dumps({"storage_root": str(chosen)}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(temporary, config)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return config, chosen


def clear_storage_root() -> bool:
    """Remove a persisted storage choice; the launcher then uses its default."""
    config = config_path()
    if not config.is_file():
        return False
    config.unlink()
    return True


def config_info() -> dict[str, object]:
    """Describe storage selection for the local settings screen."""
    return {
        "install_root": str(INSTALL_ROOT),
        "config_path": str(config_path()),
        "has_saved_choice": config_path().is_file(),
        "environment_override": ENVIRONMENT_OVERRIDE,
        "fallback_root": str(default_storage_root()),
    }


def _data_root() -> Path:
    override = os.environ.get("NEONCLIPPING_DATA_DIR")
    proposed = Path(override).expanduser() if override else STORAGE_ROOT / "data"
    return validate_within_project(proposed, "NEONCLIPPING_DATA_DIR", STORAGE_ROOT)


DATA = _data_root()

# User-visible, permanent layout. These folders all stay inside the same
# validated storage root. The flat DATA folder is retained for state, metadata
# and legacy compatibility.
DOWNLOADS = validate_within_project(STORAGE_ROOT / "downloads", "downloads root", STORAGE_ROOT)
ORIGINAL_VIDEOS = validate_within_project(DOWNLOADS / "OriginalVideos", "original videos root", STORAGE_ROOT)
PROCESSING = validate_within_project(STORAGE_ROOT / "Processing", "processing root", STORAGE_ROOT)
PROJECTS = validate_within_project(STORAGE_ROOT / "Projects", "projects root", STORAGE_ROOT)
EXPORTS = validate_within_project(STORAGE_ROOT / "Exports", "exports root", STORAGE_ROOT)
MYCLIPS = validate_within_project(STORAGE_ROOT / "MyClips", "my clips root", STORAGE_ROOT)
SETTINGS = validate_within_project(STORAGE_ROOT / "Settings", "settings root", STORAGE_ROOT)

CACHE_ROOT = validate_within_project(STORAGE_ROOT / "runtime" / "cache", "cache root", STORAGE_ROOT)
TMP_ROOT = validate_within_project(CACHE_ROOT / "tmp", "temporary root", STORAGE_ROOT)
PYTHON_CACHE_ROOT = validate_within_project(CACHE_ROOT / "python", "python cache root", STORAGE_ROOT)
PIP_CACHE_ROOT = validate_within_project(CACHE_ROOT / "pip", "pip cache root", STORAGE_ROOT)
XDG_CACHE_ROOT = validate_within_project(CACHE_ROOT / "xdg", "xdg cache root", STORAGE_ROOT)
LOG_ROOT = validate_within_project(STORAGE_ROOT / "runtime" / "logs", "log root", STORAGE_ROOT)
MODEL_ROOT = validate_within_project(STORAGE_ROOT / "runtime" / "models", "model root", STORAGE_ROOT)
HF_HOME = validate_within_project(MODEL_ROOT / "huggingface", "Hugging Face home", STORAGE_ROOT)
HF_HUB_CACHE = validate_within_project(HF_HOME / "hub", "Hugging Face hub cache", STORAGE_ROOT)


def hf_hub_dir() -> Path:
    """Local Hugging Face snapshot root used by ASR model discovery."""
    return HF_HUB_CACHE


def publish_file(source: Path, destination: Path) -> str:
    """Publish a completed file without duplicating it when a hard link works.

    Existing files are never overwritten. This keeps a user-visible folder
    and the legacy DATA folder pointing at the same bytes when possible.
    """
    source = Path(source).resolve()
    destination = Path(destination).resolve()
    validate_within_project(destination, "published file", STORAGE_ROOT)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        try:
            if source.samefile(destination):
                return "existing_hardlink"
        except OSError:
            pass
        raise StorageError(f"Refusing to overwrite existing file: {destination}")
    try:
        os.link(source, destination)
        return "hardlink"
    except OSError:
        shutil.copy2(source, destination)
        return "copy"


def layout() -> dict[str, str]:
    """User-visible storage folders, all inside the validated storage root."""
    return {
        "storage_root": str(STORAGE_ROOT),
        "original_videos": str(ORIGINAL_VIDEOS),
        "processing": str(PROCESSING),
        "projects": str(PROJECTS),
        "exports": str(EXPORTS),
        "my_clips": str(MYCLIPS),
        "data": str(DATA),
        "cache": str(CACHE_ROOT),
        "logs": str(LOG_ROOT),
        "settings": str(SETTINGS),
    }


def apply_environment() -> None:
    """Pin process-local temp/cache variables to the validated storage root."""
    values = {
        "NEONCLIPPING_PROJECT_ROOT": PROJECT_ROOT,
        "NEONCLIPPING_STORAGE_ROOT": STORAGE_ROOT,
        "NEONCLIPPING_DATA_DIR": DATA,
        "TMP": TMP_ROOT,
        "TEMP": TMP_ROOT,
        "TMPDIR": TMP_ROOT,
        "XDG_CACHE_HOME": XDG_CACHE_ROOT,
        "PIP_CACHE_DIR": PIP_CACHE_ROOT,
        "PYTHONPYCACHEPREFIX": PYTHON_CACHE_ROOT,
        "HF_HOME": HF_HOME,
        "HUGGINGFACE_HUB_CACHE": HF_HUB_CACHE,
        "TRANSFORMERS_CACHE": HF_HOME / "transformers",
    }
    for name, value in values.items():
        os.environ[name] = str(value)


def ensure_dirs() -> None:
    for path in (
        DATA,
        ORIGINAL_VIDEOS,
        PROCESSING,
        PROJECTS,
        EXPORTS,
        MYCLIPS,
        SETTINGS,
        TMP_ROOT,
        PYTHON_CACHE_ROOT,
        PIP_CACHE_ROOT,
        XDG_CACHE_ROOT,
        LOG_ROOT,
        HF_HUB_CACHE,
    ):
        path.mkdir(parents=True, exist_ok=True)


def describe() -> dict[str, str]:
    return {
        "install_root": str(INSTALL_ROOT),
        "source_root": str(SOURCE_ROOT),
        "project_root": str(PROJECT_ROOT),
        "storage_root": str(STORAGE_ROOT),
        "data": str(DATA),
        "temp": str(TMP_ROOT),
        "cache": str(CACHE_ROOT),
        "logs": str(LOG_ROOT),
        "models": str(MODEL_ROOT),
        "hf_hub": str(HF_HUB_CACHE),
        "original_videos": str(ORIGINAL_VIDEOS),
        "processing": str(PROCESSING),
        "projects": str(PROJECTS),
        "exports": str(EXPORTS),
        "my_clips": str(MYCLIPS),
        "settings": str(SETTINGS),
    }


apply_environment()
ensure_dirs()
