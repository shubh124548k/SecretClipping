@echo off
setlocal EnableExtensions

rem SecretClipping portable bootstrap.
rem This launcher deliberately creates no SUBST drive and no drive-letter alias.
rem All paths stay under the extracted installation folder, so S: and other
rem letters are never introduced at startup, shutdown or on an error path.

cd /d "%~dp0"
set "INSTALL=%CD%"
set "RC=0"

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

rem Remove only a stale mapping that already points at this exact install.
rem No replacement drive letter is selected and no unrelated mapping is touched.
powershell -NoProfile -Command "$target=$env:INSTALL.TrimEnd([char]92); foreach($line in (subst)){ if($line -match '^([A-Z]):\\:\s*=>\s*(.+)$' -and $Matches[2].TrimEnd([char]92) -ieq $target){ & subst ($Matches[1]+':') /d >nul 2>&1 } }"

set "NEONCLIPPING_PORTABLE_INSTALL=%INSTALL%"
set "NEONCLIPPING_PORT=62090"
set "NEONCLIPPING_PROJECT_ROOT=%INSTALL%"
set "NEONCLIPPING_STORAGE_ROOT=%INSTALL%"
set "NEONCLIPPING_DATA_DIR=%INSTALL%\data"
set "NEONCLIPPING_LAN="
set "NEONCLIPPING_NO_AUTOUPDATE=1"
set "NEONCLIPPING_PORTABLE=1"
set "HF_HUB_OFFLINE=1"
set "HF_DATASETS_OFFLINE=1"
set "TRANSFORMERS_OFFLINE=1"
set "PYTHONNOUSERSITE=1"
set "PYTHONDONTWRITEBYTECODE=1"
set "PATH=%INSTALL%\ffmpeg\bin;%PATH%"

echo SecretClipping is starting from "%INSTALL%".
echo No virtual drive is created. Keep this window open to stop SecretClipping.
echo Log: "%INSTALL%\logs\startup.log"
echo.

"%INSTALL%\py\python.exe" -E -s -B "%INSTALL%\app\portable_start.py"
set "RC=%ERRORLEVEL%"

echo.
if not "%RC%"=="0" (
    echo SecretClipping stopped with an error. Last log lines:
    if exist "%INSTALL%\logs\startup.log" powershell -NoProfile -Command "Get-Content -LiteralPath '%INSTALL%\logs\startup.log' -Tail 30"
) else (
    echo SecretClipping stopped cleanly.
)

:cleanup
echo This window can now be closed.
if not "%RC%"=="0" powershell -NoProfile -Command "Start-Sleep -Seconds 8"
exit /b %RC%
