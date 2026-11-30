# NeonClipping launcher (Windows). Creates .venv on first run, starts the app, opens the browser.
# All project-managed data stays on B:. There is no C: fallback.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path -LiteralPath 'B:\')) { throw 'SecretClipping requires drive B:. Project data is not allowed on C:.' }
python -B -c "import storage" | Out-Null
$env:NEONCLIPPING_PROJECT_ROOT = 'B:\SecretClipping'
$env:TEMP = 'B:\SecretClipping\runtime\cache\tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
$env:XDG_CACHE_HOME = 'B:\SecretClipping\runtime\cache\xdg'
$env:PIP_CACHE_DIR = 'B:\SecretClipping\runtime\cache\pip'
$env:HF_HOME = 'B:\SecretClipping\runtime\models\huggingface'
$env:HF_HUB_CACHE = Join-Path $env:HF_HOME 'hub'
if (-not (Test-Path .venv/Scripts/python.exe)) {
    python -m venv .venv
    .venv/Scripts/python.exe -m pip install -r requirements.txt
}
if (-not $env:NEONCLIPPING_PORT) {
    $port = 8770
    $busy = Get-NetTCPConnection -LocalPort 8770 -State Listen -ErrorAction SilentlyContinue
    if ($busy) { $port = 8771 }
    $env:NEONCLIPPING_PORT = "$port"
}
Start-Process "http://127.0.0.1:$env:NEONCLIPPING_PORT"
.venv/Scripts/python.exe app.py
