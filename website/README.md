# SecretClipping staged website — cleaned brand and download draft

This directory is an independent static website. It is **not** part of the local SecretClipping application frontend, backend, API, processing engine or build. Nothing here is published or deployed.

## What changed in this staged draft

- The user-facing brand is consistently SecretClipping. Legacy `NeonClipping` / `Neon Clipping` wording was removed from all visible page copy, headings, descriptions, buttons, documentation, FAQ, credits and download text.
- The old generic slogan was replaced with `THE LOCAL AI THAT UNDERSTANDS YOUR ENTIRE VIDEO.` and the supporting full-timeline/local-processing message.
- The Download section was reduced to one primary Windows download, four short start steps, brief system requirements and an honest local-build status.
- Build ID, ZIP filename, SHA-256, file size, file counts, staging jargon, reference scripts, installer internals and developer verification reports were removed from user-facing copy.
- All legacy GitHub links were removed from the user-facing page. No external URL is present in the HTML source.
- The existing crystal/glass CSS layers, navigation destinations, accessible disclosure controls and client-side documentation search were preserved.
- Verification details remain in this internal README and in `staged-release.json`, not in the normal user experience.

## Internal release truth

This remains a local verification draft:

- The only Windows artifact is the verified staged ZIP `downloads/SecretClipping-3.0.2-staged-20261130T050814.zip`.
- Its locally computed size is `263,796,438 bytes`; SHA-256 is `0E321D3177AE25575252CD064B4A5AB1DF4D4E76EC446EC4ED517334253A2C72`. These values are recorded in `staged-release.json`.
- `staged-release.json` keeps `status=staged_not_published`, `published=false` and `activated=false`.
- The public GitHub release remains **v1.1.0**. Its only public assets are the three historical scripts `NeonClipping-Setup.bat`, `install.ps1` and `install.sh`. They are compatibility facts recorded here for maintainers; they are not links or competing downloads on the cleaned page.
- A manifest-driven automatic updater prototype was verified only against an isolated local release server. It is not production-ready, has no public hosting, credentials or signing identity, and is not offered as a public download. The cleaned page says only that automatic updates are not active in this local build.
- No public ZIP, MSI, EXE or update package is claimed. No production updater daemon was activated.
- No Ollama package, NVIDIA component or model download is part of the staged ZIP, and the cleaned user-facing copy does not present Ollama as a requirement.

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
