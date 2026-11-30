#!/usr/bin/env python3
"""Windows portable launcher helper for SecretClipping.

The batch launcher passes the real installation folder. This helper starts the
bundled backend from that exact folder. It does not create drive mappings, copy
the package, require a particular drive letter, or require a particular folder
name. A persisted storage choice is honoured through the storage module.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import uuid
import webbrowser
from pathlib import Path

PORT = int(os.environ.get("NEONCLIPPING_PORT", "62090"))
HEALTH = f"http://127.0.0.1:{PORT}/healthz"
WELCOME = f"http://127.0.0.1:{PORT}/#welcome"
STARTUP_TIMEOUT = int(os.environ.get("NEONCLIPPING_STARTUP_TIMEOUT", "180"))


def utc() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def fail(message: str) -> "NoReturn":
    raise SystemExit("ERROR: " + message)


def install_root() -> Path:
    """Resolve and validate the actual extracted application directory."""
    raw = os.environ.get("NEONCLIPPING_PORTABLE_INSTALL", "").strip()
    if not raw:
        fail("NEONCLIPPING_PORTABLE_INSTALL is not set. Start SecretClipping from Start SecretClipping.bat.")
    install = Path(raw).expanduser().resolve()
    required = (
        "app/app.py",
        "app/portable_start.py",
        "app/storage.py",
        "py/python.exe",
        "sp/yt_dlp/__init__.py",
        "ffmpeg/bin/ffmpeg.exe",
        "ffmpeg/bin/ffprobe.exe",
    )
    missing = [relative for relative in required if not (install / relative).is_file()]
    if missing:
        fail(
            "The extracted SecretClipping package is incomplete. Missing: "
            + ", ".join(missing)
            + f". Re-extract the ZIP into a writable folder; got {install}."
        )
    return install


def writable_log_root(install: Path) -> Path:
    """Put launcher logs with the app when writable, otherwise in user storage."""
    candidates = [install / "logs"]
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        candidates.append(Path(local) / "SecretClipping" / "logs")
    else:
        candidates.append(Path.home() / ".secretclipping" / "logs")
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        try:
            resolved.mkdir(parents=True, exist_ok=True)
            probe = resolved / f".sc-write-{uuid.uuid4().hex}"
            probe.write_bytes(b"")
            probe.unlink(missing_ok=True)
            return resolved
        except OSError:
            continue
    fail("No writable log folder is available. Choose a writable installation or user folder.")


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def existing_instance_is_healthy() -> bool:
    """Return True only when the port is serving a healthy SecretClipping backend."""
    try:
        with urllib.request.urlopen(HEALTH, timeout=2) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8", "replace"))
            return payload.get("ok") is True
    except Exception:
        return False


def configure_environment(install: Path) -> dict[str, str]:
    env = os.environ.copy()
    # A stale inherited mapping from an older launcher must never be revived.
    env.pop("NEONCLIPPING_SHORT_DRIVE", None)
    env.pop("NEONCLIPPING_RELOCATED", None)
    env.update(
        {
            "NEONCLIPPING_PORTABLE_INSTALL": str(install),
            "NEONCLIPPING_PORT": str(PORT),
            "NEONCLIPPING_LAN": "",
            "NEONCLIPPING_NO_AUTOUPDATE": "1",
            "NEONCLIPPING_PORTABLE": "1",
            "HF_HUB_OFFLINE": "1",
            "HF_DATASETS_OFFLINE": "1",
            "TRANSFORMERS_OFFLINE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    for name in ("NO_PROXY", "no_proxy"):
        current = env.get(name, "").strip()
        env[name] = "127.0.0.1,localhost" + ("," + current if current else "")
    return env


def main() -> int:
    install = install_root()
    app_dir = install / "app"
    python_exe = install / "py" / "python.exe"
    backend = app_dir / "app.py"
    logs = writable_log_root(install)
    log_path = logs / "startup.log"
    log_file = log_path.open("w", encoding="utf-8", newline="\n")

    def log(message: str) -> None:
        line = f"{utc()} {message}\n"
        log_file.write(line)
        log_file.flush()
        print(message, flush=True)

    try:
        env = configure_environment(install)
        sys.path.insert(0, str(app_dir))
        os.environ.update(
            {
                "NEONCLIPPING_PORTABLE_INSTALL": str(install),
                "NEONCLIPPING_PORT": str(PORT),
            }
        )
        try:
            import storage
        except Exception as exc:
            fail("Storage setup failed: " + str(exc))

        log("SecretClipping portable startup")
        log(f"Install root: {install}")
        log(f"Python: {python_exe}")
        log("Storage: " + str(storage.describe()))
        log(f"Launcher log: {log_path}")
        if not port_is_free(PORT):
            if existing_instance_is_healthy():
                log(f"Port {PORT} is already serving a healthy SecretClipping instance.")
                if os.environ.get("NEONCLIPPING_NO_BROWSER", "") == "1":
                    log("Automatic browser opening disabled for this verification run.")
                else:
                    try:
                        webbrowser.open(WELCOME, new=2)
                        log("Opened the existing instance: " + WELCOME)
                    except Exception as exc:
                        log("Browser could not be opened automatically: " + str(exc))
                return 0
            fail(
                f"Port {PORT} is in use by another application. Close it or set "
                "NEONCLIPPING_PORT to a free port, then start SecretClipping again."
            )
        log(f"Port {PORT} is free.")

        log("Starting backend: " + str(backend))
        # The bundled embedded Python uses python312._pth and does not add the
        # script directory to sys.path. Insert it explicitly before running
        # app.py so imports resolve from the portable app tree.
        backend_code = (
            "import runpy,sys;"
            f"sys.path.insert(0, {str(app_dir)!r});"
            f"runpy.run_path({str(backend)!r}, run_name='__main__')"
        )
        process = subprocess.Popen(
            [str(python_exe), "-E", "-s", "-B", "-c", backend_code],
            cwd=str(app_dir),
            env=env,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        (logs / "backend.pid").write_text(str(process.pid), encoding="utf-8", newline="\n")
        log(f"Backend PID: {process.pid}")

        healthy = False
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            if process.poll() is not None:
                fail(f"Backend exited during startup with code {process.poll()}.")
            try:
                with urllib.request.urlopen(HEALTH, timeout=1) as response:
                    if response.status == 200:
                        healthy = True
                        break
            except Exception:
                time.sleep(0.4)
        if not healthy:
            fail(f"Backend did not become healthy within {STARTUP_TIMEOUT} seconds.")
        log("Backend health check: PASS")

        if os.environ.get("NEONCLIPPING_NO_BROWSER", "") != "1":
            try:
                webbrowser.open(WELCOME, new=2)
                log("Browser opened: " + WELCOME)
            except Exception as exc:
                log("Browser could not be opened automatically: " + str(exc))
        else:
            log("Automatic browser opening disabled for this verification run.")

        code = process.wait()
        log(f"Backend stopped with exit code {code}.")
        return code
    except SystemExit as exc:
        log(str(exc))
        return 1 if str(exc).startswith("ERROR:") else 0
    except Exception as exc:
        log("Unhandled portable startup error: " + repr(exc))
        return 1
    finally:
        pid_file = logs / "backend.pid"
        if pid_file.is_file():
            pid_file.unlink(missing_ok=True)
        log_file.close()


if __name__ == "__main__":
    sys.exit(main())
