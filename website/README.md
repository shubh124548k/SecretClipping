# SecretClipping public website - Phase 11

This directory is an independent static website. It is **not** part of the local SecretClipping application frontend, backend, API, processing engine or build.

Part A foundation:

- the reusable website design system;
- the responsive glass navbar;
- the premium homepage and hero;
- an illustrative workflow composition;
- honest, non-functional Download status copy for later release integration.

Part B adds:

- a six-part Features experience with unique original visual compositions;
- a Showcase with one genuine current-engine render and one genuine build comparison;
- a keyboard, pointer and touch accessible comparison slider;
- illustrative category scenes where no genuine category asset was available.

Part C adds:

- a five-step How It Works narrative with distinct original visual compositions;
- a seven-step Getting Started guide based on repository-verified setup and launch scripts;
- eleven small documentation topics with lightweight, client-side only search;
- About, Privacy Philosophy, Credits & Licensing and an accessible FAQ;
- expanded navigation while preserving every Part A and Part B destination;
- no download, installer, updater or release integration.

Part D adds:

- an honest Download experience for the verified GitHub release `v1.1.0`;
- direct links to the three real release script assets, with sizes and SHA-256 values verified from downloaded bytes;
- an explicit no-ZIP / no-MSI / no-EXE package status instead of a fake download button;
- actual documented system requirements and links to the verified setup guide and release notes;
- a new isolated `site-download.css` layer inside the established crystal/glass design system;
- final integration of Parts A, B, C and D without changing the local application.

Part E adds:

- an isolated `site-mobile.css` refinement layer for phones, tablets and landscape handsets;
- compact, still-layered hero glass compositions instead of hiding the floating workflow;
- 44px-or-larger touch targets for mobile navigation, documentation navigation, search, guide links, FAQ and footer links;
- responsive spacing and readable typography from 320px phones through tablets, with desktop layouts preserved;
- reduced-motion, reduced-transparency and touch-hover fallbacks without changing the crystal/glass identity.

Part F adds:

- a dedicated `site-cinematic.css` layer loaded after Part E, with no new script, framework, renderer or dependency;
- a massive, subtle SECRETCLIPPING hero wordmark and a refined in-content brandline;
- an original transparent CSS 3D crystal loop built from layered glass orbits, facets and reflections, integrated with the existing workflow stage;
- an original four-stage storytelling composition immediately after the hero: long video, analysis, discovered moments and short-form output;
- restrained transform/opacity animation with reduced-motion, reduced-transparency, touch-hover and small-screen fallbacks;
- recomposed mobile hero and storytelling layouts that preserve the crystal visual instead of hiding it.

No Part A, B, C, D or E CSS/JavaScript file was rewritten. Existing product claims, verified release facts and all established navigation destinations remain unchanged.

Phase 12 is deliberately not present.

## Files

```text
website/
├── index.html
├── README.md
└── assets/
    ├── css/
    │   ├── site.css
    │   ├── site-sections.css
    │   ├── site-guides.css
    │   ├── site-download.css
    │   ├── site-mobile.css
    │   └── site-cinematic.css
    ├── js/
    │   ├── site.js
    │   ├── site-b.js
    │   └── site-c.js
    └── media/
        ├── showcase-current-render.mp4
        ├── showcase-current-render-poster.jpg
        ├── compare-original-build.jpg
        └── compare-current-build.jpg
```

There is no package manager, framework, CDN, external font, build step, backend, route, database or application import. Documentation search reads only the current DOM and makes no network or storage calls.

## Local preview

Use a static server on its own port. Keep temporary/cache files on `B:`.

```powershell
$env:TEMP = 'B:\SecretClipping\verification\opencode_tmp'
$env:TMP = 'B:\SecretClipping\verification\opencode_tmp'
$env:TMPDIR = 'B:\SecretClipping\verification\opencode_tmp'
python -m http.server 8899 --directory 'B:\SecretClipping\verification\neonclipping-main\website'
```

Open `http://127.0.0.1:8899/`. This is independent of the local application server.

## Separation rules

- The site uses only relative `./assets/` paths for executable references.
- It never imports application frontend or backend modules.
- It does not call application endpoints.
- It makes no external network requests; external URLs that appear in guide copy are instructions, not loaded resources.
- It contains no form, account control, payment control, fake player, fake installer, fabricated statistics or fake support channel.
- All new workflow, guide and About artwork is original CSS illustration and is labelled illustrative where it could be mistaken for software output.
- The showcase video is a genuine local current-engine render; comparison images are a reconstructed original-build output and a genuine current-build export of the same segment. The comparison is not raw source footage versus a final clip.
- Getting Started and Documentation describe only repository-verified files and behaviour. They do not claim a compiled Windows installer, a release package on this site, a verified Mac release, or an automatic updater daemon.
- Download links point only to the three genuine GitHub `v1.1.0` script assets. No ZIP, MSI or EXE release package is claimed, and no download file is hosted by this static site.
- External GitHub links are user-activated navigation only; they are not loaded as page resources and the site makes no automatic external request.
- Privacy copy distinguishes local media processing from source fetching, dependency and update checks, first-use model downloads, optional LAN mode and optional configured diagnostics.
- Credits copy reports the repository licence conflict instead of declaring a settled licence.

`docs/index.html` is left untouched because it is part of the existing published-site parity contract and is outside Parts A/B/C scope.
