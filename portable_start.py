#!/usr/bin/env python3
"""Portable launcher template with no SUBST drive dependency.

The batch launcher passes the real installation folder. This helper never reads
or propagates NEONCLIPPING_SHORT_DRIVE, so an inherited stale S: value cannot
recreate the virtual drive after the launcher exits. The package may be
extracted on any local drive; no B: requirement is imposed here.
"""
from __future__ import annotations

import datetime as dt
import os
import socket
import subprocess
import sys
import time
import urllib.request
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
    raw = os.environ.get("NEONCLIPPING_PORTABLE_INSTALL", "").strip()
    if not raw:
        fail("NEONCLIPPING_PORTABLE_INSTALL is not set. Start SecretClipping from Start SecretClipping.bat.")
    install = Path(raw).resolve()
    if not install.is_dir():
        fail(f"Portable install folder does not exist: {install}")
    return install


def port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def configure_environment(install: Path) -> tuple[dict[str, str], Path, Path]:
    env = os.environ.copy()
    # Drop stale mapping state inherited from an older launcher/install.
    env.pop("NEONCLIPPING_SHORT_DRIVE", None)
    app_dir = install / "app"
    python_exe = install / "py" / "python.exe"
    env.update(
        {
            "NEONCLIPPING_PROJECT_ROOT": str(install),
            "NEONCLIPPING_STORAGE_ROOT": str(install),
            "NEONCLIPPING_DATA_DIR": str(install / "data"),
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
    return env, app_dir, python_exe


def main() -> int:
    install = install_root()
    backend = install / "app" / "app.py"
    if not backend.is_file():
        fail(f"Bundled backend was not found at {backend}.")

    logs = install / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log_file = (logs / "startup.log").open("w", encoding="utf-8", newline="\n")

    def log(message: str) -> None:
        log_file.write(f"{utc()} {message}\n")
        log_file.flush()
        print(message, flush=True)

    try:
        env, app_dir, _python_exe = configure_environment(install)
        os.environ.pop("NEONCLIPPING_SHORT_DRIVE", None)
        os.environ.update(
            {
                "NEONCLIPPING_PROJECT_ROOT": env["NEONCLIPPING_PROJECT_ROOT"],
                "NEONCLIPPING_STORAGE_ROOT": env["NEONCLIPPING_STORAGE_ROOT"],
                "NEONCLIPPING_DATA_DIR": env["NEONCLIPPING_DATA_DIR"],
            }
        )
        import storage  # validates the portable storage root and creates isolated dirs

        log("SecretClipping portable startup")
        log(f"Install root: {install}")
        log("Storage: " + str(storage.describe()))
        if not port_is_free(PORT):
            fail(f"Port {PORT} is already in use. Close the existing SecretClipping window before starting another copy.")
        log(f"Port {PORT} is free.")

        log("Starting backend: " + str(backend))
        # Embedded Python uses python312._pth and does not add the script dir.
        backend_code = (
            "import runpy,sys;"
            f"sys.path.insert(0, {str(app_dir)!r});"
            f"runpy.run_path({str(backend)!r}, run_name='__main__')"
        )
        process = subprocess.Popen(
            [sys.executable, "-E", "-s", "-B", "-c", backend_code],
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
