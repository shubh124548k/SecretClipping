@echo off
setlocal EnableExtensions

rem SecretClipping portable bootstrap.
rem The package starts from the folder where it was extracted. No drive
rem mapping, package copy, SUBST alias, fixed drive letter or fixed folder name
rem is used. All path handling, storage selection, backend startup, health
rem checking and cleanup happen in app\portable_start.py.

cd /d "%~dp0"
set "INSTALL=%CD%"
set "RC=0"
set "NEONCLIPPING_SHORT_DRIVE="
set "PREFLIGHT_PORT=%NEONCLIPPING_PORT%"
if not defined PREFLIGHT_PORT set "PREFLIGHT_PORT=62090"

powershell -NoProfile -Command "$p=$env:PREFLIGHT_PORT; try { $r=Invoke-WebRequest -UseBasicParsing -Uri ('http://127.0.0.1:'+$p+'/healthz') -TimeoutSec 2; if ($r.StatusCode -eq 200 -and $r.Content -match 'ok.{0,10}true') { exit 0 } } catch { }; exit 1"
if not errorlevel 1 (
    echo SecretClipping is already running. Opening the existing window.
    if /i not "%NEONCLIPPING_NO_BROWSER%"=="1" start "" "http://127.0.0.1:%PREFLIGHT_PORT%/#welcome"
    exit /b 0
)

if not exist "%INSTALL%\py\python.exe" (
    echo ERROR: Bundled Python was not found.
    echo Expected: "%INSTALL%\py\python.exe"
    set "RC=1"
    goto :cleanup
)
if not exist "%INSTALL%\app\app.py" (
    echo ERROR: SecretClipping backend was not found.
    echo Expected: "%INSTALL%\app\app.py"
    set "RC=1"
    goto :cleanup
)
if not exist "%INSTALL%\app\portable_start.py" (
    echo ERROR: Portable startup helper was not found.
    echo Expected: "%INSTALL%\app\portable_start.py"
    set "RC=1"
    goto :cleanup
)
if not exist "%INSTALL%\app\storage.py" (
    echo ERROR: Portable storage helper was not found.
    echo Expected: "%INSTALL%\app\storage.py"
    set "RC=1"
    goto :cleanup
)
if not exist "%INSTALL%\sp\yt_dlp\__init__.py" (
    echo ERROR: Bundled yt_dlp was not found.
    set "RC=1"
    goto :cleanup
)
if not exist "%INSTALL%\ffmpeg\bin\ffmpeg.exe" (
    echo ERROR: Bundled FFmpeg was not found.
    set "RC=1"
    goto :cleanup
)
if not exist "%INSTALL%\ffmpeg\bin\ffprobe.exe" (
    echo ERROR: Bundled FFprobe was not found.
    set "RC=1"
    goto :cleanup
)

set "PATH=%INSTALL%\ffmpeg\bin;%PATH%"
set "NEONCLIPPING_PORTABLE_INSTALL=%INSTALL%"

echo SecretClipping is starting from: "%INSTALL%"
echo Keep this window open. Close it to stop SecretClipping.
echo.

"%INSTALL%\py\python.exe" -E -s -B "%INSTALL%\app\portable_start.py"
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo SecretClipping stopped with an error. Startup log:
    if exist "%INSTALL%\logs\startup.log" (
        set "SC_LOG=%INSTALL%\logs\startup.log"
        powershell -NoProfile -Command "Get-Content -LiteralPath $env:SC_LOG -Tail 30"
    ) else (
        echo No launcher log was created. Check the error above.
    )
) else (
    echo SecretClipping stopped cleanly.
)
goto :cleanup

:cleanup
echo This window can now be closed.
if not "%RC%"=="0" powershell -NoProfile -Command "Start-Sleep -Seconds 8"
exit /b %RC%
