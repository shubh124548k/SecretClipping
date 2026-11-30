# SecretClipping website — brand/download source

This directory is an independent static website. It is **not** part of the local SecretClipping application frontend, backend, API, processing engine or build.

## What this website provides

- The user-facing brand is consistently SecretClipping. Legacy `NeonClipping` / `Neon Clipping` wording was removed from visible page copy, headings, descriptions, buttons, documentation, FAQ, credits and download text.
- The official positioning is `THE LOCAL AI THAT UNDERSTANDS YOUR ENTIRE VIDEO.` with the supporting full-timeline/local-processing message.
- The Download section provides one primary Windows download, four short start steps, brief system requirements and an honest build status.
- Build ID, ZIP filename, SHA-256, file size, file counts, staging jargon, reference scripts, installer internals and developer verification reports are not shown in normal user-facing copy.
- The website makes no external network requests. The only external anchor is the verified GitHub Release download for the Windows ZIP.
- The existing crystal/glass CSS layers, navigation destinations, accessible disclosure controls and client-side documentation search are preserved.
- Verification details remain in this internal README and in `staged-release.json`.

## Internal release truth

- The Windows artifact is `SecretClipping-3.0.2-staged-20261130T050814.zip`.
- Its verified size is `263,796,438 bytes`; SHA-256 is `0E321D3177AE25575252CD064B4A5AB1DF4D4E76EC446EC4ED517334253A2C72`. These values are recorded in `staged-release.json`.
- Published GitHub Release: `https://github.com/shubh124548k/SecretClipping/releases/tag/v3.0.2`
- Verified direct download URL: `https://github.com/shubh124548k/SecretClipping/releases/download/v3.0.2/SecretClipping-3.0.2-staged-20261130T050814.zip`
- `staged-release.json` records the published GitHub release metadata and keeps `activated=false` (no auto-update activation/signing).
- The 263 MB ZIP is not committed to Git; it is published only as the GitHub Release asset.
- No Ollama package, NVIDIA component or model download is part of the ZIP, and the user-facing copy does not present Ollama as a requirement.

## Files

```text
website/
├── index.html
├── README.md
├── staged-release.json
├── assets/
│   ├── css/
│   │   ├── site.css
│   │   ├── site-sections.css
│   │   ├── site-guides.css
│   │   ├── site-download.css
│   │   ├── site-mobile.css
│   │   ├── site-cinematic.css
│   │   └── site-staging-status.css
│   ├── js/
│   │   ├── site.js
│   │   ├── site-b.js
│   │   └── site-c.js
│   └── media/
│       ├── showcase-current-render.mp4
│       ├── showcase-current-render-poster.jpg
│       ├── compare-original-build.jpg
│       └── compare-current-build.jpg
├── downloads/
│   └── SecretClipping-3.0.2-staged-20261130T050814.zip
├── scripts/
│   ├── check-website-staging.js
│   └── serve_staging_local.py
└── validation/
    ├── node-check.log
    └── static-check.log
```

There is no package manager, framework, CDN, external font, build step, backend, route, database or application import. Documentation search reads only the current DOM and makes no network or storage calls.

## Local preview

Use the local-only staging server, not a plain `python -m http.server`. The staging server sends `no-store` headers and redirects superseded ZIP names to the current verified ZIP.

```powershell
$env:TEMP = 'B:\SecretClipping\runtime\cache\tmp'
$env:TMP = $env:TEMP
$env:TMPDIR = $env:TEMP
python -B 'B:\SecretClipping\release_integration\20261129T165636Z\website\scripts\serve_staging_local.py' 8899
```

Open `http://127.0.0.1:8899/`. This is independent of the local application server and is for preview only; do not publish or deploy this draft.

## Draft verification

Node.js is the only requirement. Run these commands from this draft directory; no package install, network access or published-site modification is involved.

```powershell
New-Item -ItemType Directory -Force -Path validation | Out-Null

$jsCheckFiles = @(
  'assets/js/site.js',
  'assets/js/site-b.js',
  'assets/js/site-c.js',
  'scripts/check-website-staging.js'
)

$jsCheckLog = @()
foreach ($file in $jsCheckFiles) {
  $output = & node --check $file 2>&1
  $jsCheckLog += "node --check $file => exit $LASTEXITCODE"
  if ($output) { $jsCheckLog += $output }
}
Set-Content -LiteralPath validation\node-check.log -Value $jsCheckLog -Encoding UTF8

$checkerOutput = & node scripts/check-website-staging.js 2>&1
$checkerExit = $LASTEXITCODE
Set-Content -LiteralPath validation\static-check.log -Value ($checkerOutput + "EXIT_CODE: $checkerExit") -Encoding UTF8
$checkerOutput
```

The static checker verifies that the cleaned page contains the new official positioning and simple download copy; that no legacy branding, technical download detail or external URL is visible; that exactly one real ZIP download exists and matches the internal metadata; that the metadata remains inactive; that every local reference resolves; that every JavaScript file parses; and that no external resource, form, analytics hook or scripted network call was added. It makes no network request itself.

## Separation rules

- The site uses only relative `./assets/` paths for executable references.
- It never imports application frontend or backend modules and does not call application endpoints.
- It makes no external network requests. No external navigation link remains in the cleaned user-facing page.
- It contains no form, account control, payment control, fake player, fake installer, fabricated statistics or fake support channel.
- All workflow, guide and About artwork is original CSS illustration and is labelled illustrative where it could be mistaken for software output.
- The showcase uses only original CSS simulations and illustrations created for this page. No creator, livestream, third-party footage or claimed exported output appears in the showcase.
- Getting Started and Documentation describe the portable ZIP workflow only. They do not claim a compiled Windows installer, a Mac release, a public production release or an active updater.
- The Download section exposes one local verification ZIP for testing only. It is not a public release. All verification detail is internal to this README and `staged-release.json`.
- Privacy copy distinguishes local media processing from optional network features without presenting inaccurate absolute privacy claims.
- Credits copy reports the repository licence conflict instead of declaring a settled licence.

`docs/index.html` outside the staged site scope remains untouched.
