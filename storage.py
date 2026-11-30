"""Central storage policy for SecretClipping / NeonClipping.

Every project-managed path is required to resolve under ``B:\\SecretClipping``.
There is deliberately no fallback to C: or any other drive: if B: is missing,
or an override points outside the project root, import fails with a clear error.

Import this module before ``compat``, ``ytdl`` and ``report`` so cache/temp
environment variables are in place before third-party libraries initialize.
"""
from __future__ import annotations

import os
from pathlib import Path

REQUIRED_DRIVE = "B:"
PROJECT_FOLDER = "SecretClipping"

class StorageError(RuntimeError):
    """Raised when a configured storage path would leave the B: project root."""


SOURCE_ROOT = Path(__file__).resolve().parent
ROOT = SOURCE_ROOT


def _default_project_root() -> Path:
    """The authoritative checkout is ``<project root>/verification/<app>``."""
    try:
        candidate = SOURCE_ROOT.parents[1]
    except IndexError:
        candidate = SOURCE_ROOT
    return candidate.resolve()


PROJECT_ROOT = Path(
    os.environ.get("NEONCLIPPING_PROJECT_ROOT", str(_default_project_root()))
).resolve()


def ensure_b_available() -> None:
    if not os.path.exists(f"{REQUIRED_DRIVE}\\"):
        raise StorageError(
            f"SecretClipping requires drive {REQUIRED_DRIVE}, but it is not available. "
            "Project data is not allowed on C:."
        )


def validate_on_b(path: os.PathLike[str] | str, label: str) -> Path:
    """Resolve ``path`` and require it to be on B:; never create a fallback path."""
    ensure_b_available()
    resolved = Path(path).resolve()
    if resolved.drive.upper() != REQUIRED_DRIVE:
        raise StorageError(
            f"{label} must be on drive {REQUIRED_DRIVE}; got {resolved}. "
            "SecretClipping project data is not allowed on C:."
        )
    return resolved


def validate_within_project(
    path: os.PathLike[str] | str, label: str, root: Path | None = None
) -> Path:
    """Require ``path`` to be on B: and below the authoritative project root."""
    base = validate_on_b(root or PROJECT_ROOT, "project root")
    resolved = validate_on_b(path, label)
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise StorageError(
            f"{label} must be inside {base}; got {resolved}. "
            "No C: or external-drive fallback is permitted."
        ) from exc
    return resolved


def _data_root() -> Path:
    if PROJECT_ROOT.name.lower() != PROJECT_FOLDER.lower():
        raise StorageError(
            f"Project root must be {REQUIRED_DRIVE}\\{PROJECT_FOLDER}; got {PROJECT_ROOT}."
        )
    override = os.environ.get("NEONCLIPPING_DATA_DIR")
    proposed = Path(override).resolve() if override else (SOURCE_ROOT / "data").resolve()
    return validate_within_project(proposed, "NEONCLIPPING_DATA_DIR")


DATA = _data_root()
CACHE_ROOT = validate_within_project(PROJECT_ROOT / "runtime" / "cache", "cache root")
TMP_ROOT = validate_within_project(CACHE_ROOT / "tmp", "temporary root")
PYTHON_CACHE_ROOT = validate_within_project(CACHE_ROOT / "python", "python cache root")
PIP_CACHE_ROOT = validate_within_project(CACHE_ROOT / "pip", "pip cache root")
XDG_CACHE_ROOT = validate_within_project(CACHE_ROOT / "xdg", "xdg cache root")
LOG_ROOT = validate_within_project(PROJECT_ROOT / "runtime" / "logs", "log root")
MODEL_ROOT = validate_within_project(PROJECT_ROOT / "runtime" / "models", "model root")
HF_HOME = validate_within_project(MODEL_ROOT / "huggingface", "Hugging Face home")
HF_HUB_CACHE = validate_within_project(HF_HOME / "hub", "Hugging Face hub cache")


def hf_hub_dir() -> Path:
    """B:-only Hugging Face snapshot root used by ASR model discovery."""
    return HF_HUB_CACHE


def apply_environment() -> None:
    """Pin process-local temp/cache variables to B: before libraries read them."""
    values = {
        "NEONCLIPPING_PROJECT_ROOT": PROJECT_ROOT,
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
        "source_root": str(SOURCE_ROOT),
        "project_root": str(PROJECT_ROOT),
        "data": str(DATA),
        "temp": str(TMP_ROOT),
        "cache": str(CACHE_ROOT),
        "logs": str(LOG_ROOT),
        "models": str(MODEL_ROOT),
        "hf_hub": str(HF_HUB_CACHE),
    }


apply_environment()
ensure_dirs()
