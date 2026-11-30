#!/usr/bin/env node
/* Static-only checker for the cleaned staged website. */
/* No network, no dependencies, no writes to any published site. */

'use strict';

const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const { spawnSync } = require('child_process');

const ROOT = path.resolve(__dirname, '..');
const HTML_FILE = path.join(ROOT, 'index.html');
const README_FILE = path.join(ROOT, 'README.md');
const CSS_DIR = path.join(ROOT, 'assets', 'css');
const JS_DIR = path.join(ROOT, 'assets', 'js');
const CHECKER_FILE = __filename;
const STAGED_RELEASE_FILE = path.join(ROOT, 'staged-release.json');
let STAGED_ZIP_URL = '';

const REQUIRED_VISIBLE_PHRASES = [
  'the local ai that understands your entire video',
  'from the first frame to the final moment',
  'download secretclipping',
  'download for windows',
  'get the portable windows version',
  'extract the zip',
  'start secretclipping.bat',
  'system requirements',
  'verified github release asset'
];

const FORBIDDEN_VISIBLE_TERMS = [
  'neonclipping',
  'neon clipping',
  'sha-256',
  'build id',
  'staged-release.json',
  'staging only',
  'v1.1.0',
  'reference release scripts',
  'setup script',
  'git clone',
  'ollama',
  'neonclipping_',
  'manifest-driven',
  'update package',
  'developer verification',
  'python package details'
];

const results = [];

function check(name, ok, detail) {
  results.push({ name: name, ok: Boolean(ok), detail: detail || '' });
}

function readText(file) {
  return fs.readFileSync(file, 'utf8');
}

function rel(file) {
  return path.relative(ROOT, file).split(path.sep).join('/');
}

function listFiles(dir, extension) {
  if (!fs.existsSync(dir)) return [];
  const output = [];
  fs.readdirSync(dir, { withFileTypes: true }).forEach(function (entry) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      output.push.apply(output, listFiles(full, extension));
    } else if (!extension || entry.name.endsWith(extension)) {
      output.push(full);
    }
  });
  return output;
}

function decodeEntities(value) {
  return value
    .replace(/&amp;/g, '&')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>');
}

function visibleText(fragment) {
  return decodeEntities(fragment.replace(/<[^>]*>/g, ' ')).replace(/\s+/g, ' ').trim();
}

function getAttr(tag, name) {
  const patterns = [
    new RegExp('\\b' + name + '\\s*=\\s*"([^"]*)"', 'i'),
    new RegExp('\\b' + name + "\\s*=\\s*'([^']*)'", 'i'),
    new RegExp('\\b' + name + '\\s*=\\s*([^\\s>]+)', 'i')
  ];
  for (const pattern of patterns) {
    const match = pattern.exec(tag);
    if (match) return decodeEntities(match[1].trim());
  }
  return '';
}

function hasAttr(tag, name) {
  return new RegExp('\\b' + name + '(?:(?:\\s*=)|(?:\\s+)|(?:=>))', 'i').test(tag);
}

function findTags(html, names) {
  return html.match(new RegExp('<(?:' + names.join('|') + ')\\b[^>]*>', 'gi')) || [];
}

function findAnchors(html) {
  return html.match(/<a\b[^>]*>[\s\S]*?<\/a>/gi) || [];
}

function findButtons(html) {
  return html.match(/<button\b[^>]*>[\s\S]*?<\/button>/gi) || [];
}

function innerHtml(tag, name) {
  const opening = new RegExp('^<' + name + '\\b[^>]*>', 'i');
  const closing = new RegExp('</' + name + '>$', 'i');
  return tag.replace(opening, '').replace(closing, '');
}

function isExternalUrl(url) {
  return /^(?:https?:)?\/\//i.test(String(url).trim());
}

function isSkippableUrl(url) {
  const value = String(url).trim();
  return !value || value.charAt(0) === '#' || /^data:/i.test(value) ||
    /^(?:mailto|tel):/i.test(value) || isExternalUrl(value);
}

function findUrls(html) {
  const matches = html.match(/(?:https?:)?\/\/[^\s"'<>)]+/gi) || [];
  return Array.from(new Set(matches.map(decodeEntities)));
}

function collectHtmlRefs(html) {
  const refs = [];
  const pattern = /\b(?:src|href|poster|data)\s*=\s*(["'])(.*?)\1/gi;
  let match;
  while ((match = pattern.exec(html)) !== null) {
    const url = decodeEntities(match[2].trim());
    if (!isSkippableUrl(url)) refs.push({ file: HTML_FILE, ref: url });
  }
  return refs;
}

function collectCssRefs(cssFiles) {
  const refs = [];
  cssFiles.forEach(function (file) {
    const text = readText(file);
    const pattern = /url\(\s*(['"]?)([^'")]+)\1\s*\)/gi;
    let match;
    while ((match = pattern.exec(text)) !== null) {
      const url = decodeEntities(match[2].trim());
      if (!isSkippableUrl(url)) refs.push({ file: file, ref: url });
    }
  });
  return refs;
}

function resolveRef(filePath, ref) {
  const clean = ref.split(/[?#]/)[0];
  let decoded = clean;
  try {
    decoded = decodeURIComponent(clean);
  } catch (error) {
    decoded = clean;
  }
  return path.resolve(path.dirname(filePath), decoded);
}

function run() {
  const requiredFiles = [HTML_FILE, README_FILE, CSS_DIR, JS_DIR, STAGED_RELEASE_FILE, CHECKER_FILE]
    .filter(function (file) { return !fs.existsSync(file); });
  check('Required draft paths exist', requiredFiles.length === 0,
    requiredFiles.length ? requiredFiles.map(rel).join(', ') : 'all present');
  if (requiredFiles.length) return;

  const html = readText(HTML_FILE);
  const readme = readText(README_FILE);
  const normalizedVisible = visibleText(html).replace(/\s+/g, ' ').trim().toLowerCase();
  const normalizedReadme = readme.replace(/\s+/g, ' ').trim().toLowerCase();
  const cssFiles = listFiles(CSS_DIR, '.css');
  const jsFiles = listFiles(JS_DIR, '.js').concat([CHECKER_FILE]);
  const anchors = findAnchors(html).map(function (tag) {
    return { tag: tag, href: getAttr(tag, 'href'), text: visibleText(innerHtml(tag, 'a')) };
  });

  let staged = null;
  try {
    staged = JSON.parse(readText(STAGED_RELEASE_FILE));
  } catch (error) {
    staged = null;
  }
  check('Staged metadata parses', staged !== null);
  if (staged) {
    STAGED_ZIP_URL = String(staged.download_url || staged.local_url || '');
    const expectedReleaseUrl = String(staged.release_url || '');
    const localZipRef = String(staged.local_url || '');
    const published = staged.published === true && staged.status === 'published_github_release';
    check('Staged release metadata state is valid',
      (staged.status === 'staged_not_published' && staged.published === false && staged.activated === false) ||
      (published && staged.activated === false && /^https:\/\/github\.com\/.+\/releases\/download\/.+\.zip$/i.test(STAGED_ZIP_URL)),
      String(staged.status));

    const zipPath = localZipRef ? path.resolve(ROOT, localZipRef) : '';
    if (zipPath) {
      check('Local staged ZIP file exists when referenced', fs.existsSync(zipPath), rel(zipPath));
      if (fs.existsSync(zipPath)) {
        const bytes = fs.readFileSync(zipPath);
        const digest = crypto.createHash('sha256').update(bytes).digest('hex').toUpperCase();
        check('Staged ZIP size matches metadata', bytes.length === Number(staged.size_bytes),
          bytes.length + ' bytes');
        check('Staged ZIP SHA-256 matches metadata', digest === String(staged.sha256).toUpperCase(), digest);
      }
    }

    const primary = anchors.filter(function (anchor) {
      return anchor.href === STAGED_ZIP_URL && /download for windows/i.test(anchor.text) &&
        /site-download__button/.test(anchor.tag);
    });
    check('Exactly one primary Windows download', primary.length === 1, 'count=' + primary.length);

    const otherZipAnchors = anchors.filter(function (anchor) {
      return /\.zip(?:$|\?|#)/i.test(anchor.href) && anchor.href !== STAGED_ZIP_URL;
    });
    check('No secondary ZIP download anchors', otherZipAnchors.length === 0,
      otherZipAnchors.length ? otherZipAnchors.map(function (a) { return a.href; }).join(', ') : 'one ZIP anchor');

    if (published) {
      check('Published release URL recorded', /^https:\/\/github\.com\/.+\/releases\/tag\/.+/.test(expectedReleaseUrl), expectedReleaseUrl);
    }
  }

  REQUIRED_VISIBLE_PHRASES.forEach(function (phrase) {
    check('Clean page copy present: ' + phrase, normalizedVisible.includes(phrase));
  });

  const forbidden = FORBIDDEN_VISIBLE_TERMS.filter(function (term) {
    return normalizedVisible.includes(term);
  });
  check('No legacy or developer detail in user-facing copy', forbidden.length === 0,
    forbidden.length ? forbidden.join(', ') : 'visible copy inspected');

  const allowedExternal = new Set([STAGED_ZIP_URL].filter(function (u) {
    return /^https:\/\/github\.com\/.+\/releases\/download\/.+\.zip$/i.test(u);
  }));
  const externalAnchors = anchors
    .filter(function (anchor) { return isExternalUrl(anchor.href) && !allowedExternal.has(anchor.href); })
    .map(function (anchor) { return anchor.href; });
  check('No external download or legacy links', externalAnchors.length === 0,
    externalAnchors.length ? externalAnchors.join(', ') : (allowedExternal.size ? 'verified release download allowed' : 'zero external anchors'));

  check('Build status section present',
    /<section\b[^>]*\bdata-build-status\b[^>]*>[\s\S]*?<\/section>/i.test(html));
  check('Staging CSS linked exactly once',
    (html.match(/href="\.\/assets\/css\/site-staging-status\.css"/g) || []).length === 1);
  check('Four-step setup guide linked',
    anchors.some(function (anchor) {
      return anchor.href === '#getting-started' && /four-step setup guide/i.test(anchor.text);
    }));

  check('Internal README records actual artifact truth',
    normalizedReadme.includes('github release') &&
    normalizedReadme.includes('node --check') &&
    normalizedReadme.includes('node scripts/check-website-staging.js'));
  if (staged) {
    check('Internal README records ZIP hash and size',
      normalizedReadme.includes(String(staged.sha256).toLowerCase()) &&
      normalizedReadme.includes(Number(staged.size_bytes).toLocaleString('en-US')));
    if (staged.published === true) {
      check('Internal README records release URL', normalizedReadme.includes(String(staged.release_url || '').toLowerCase()));
    }
  }

  const downloadLike = /download|setup script|powershell script|shell script|installer|\bzip\b|\bmsi\b|\bexe\b|update package|updater/i;
  const fakeActions = [];
  anchors.forEach(function (anchor) {
    const flagged = downloadLike.test(anchor.text) || hasAttr(anchor.tag, 'download');
    if (!flagged || anchor.href.charAt(0) === '#') return;
    if (anchor.href !== STAGED_ZIP_URL) {
      fakeActions.push('anchor "' + anchor.text + '" -> ' + (anchor.href || '(none)'));
    }
  });
  findButtons(html).forEach(function (tag) {
    const text = visibleText(innerHtml(tag, 'button'));
    if (downloadLike.test(text) || hasAttr(tag, 'download')) {
      fakeActions.push('button "' + text + '"');
    }
  });
  check('No fake download buttons', fakeActions.length === 0,
    fakeActions.length ? fakeActions.join('; ') : 'one real ZIP download');

  const refs = collectHtmlRefs(html).concat(collectCssRefs(cssFiles));
  const missingRefs = [];
  refs.forEach(function (ref) {
    if (!fs.existsSync(resolveRef(ref.file, ref.ref))) {
      missingRefs.push(rel(ref.file) + ' -> ' + ref.ref);
    }
  });
  check('All local assets referenced exist', missingRefs.length === 0,
    missingRefs.length ? missingRefs.join(', ') : refs.length + ' references checked');

  jsFiles.forEach(function (file) {
    const run = spawnSync(process.execPath, ['--check', file], { encoding: 'utf8' });
    check('JS parses: ' + rel(file), run.status === 0,
      run.status === 0 ? '' : (run.stderr || ('exit ' + run.status)).trim());
  });

  const externalResources = [];
  findTags(html, ['script', 'link', 'img', 'source', 'video', 'audio', 'iframe', 'embed', 'object'])
    .forEach(function (tag) {
      const url = getAttr(tag, 'src') || getAttr(tag, 'href') ||
        getAttr(tag, 'poster') || getAttr(tag, 'data');
      if (isExternalUrl(url)) externalResources.push(visibleText(tag).slice(0, 120));
    });
  check('No external loaded resources', externalResources.length === 0,
    externalResources.length ? externalResources.join('; ') : 'resource tags inspected');

  const externalCss = cssFiles.filter(function (file) {
    const text = readText(file);
    return /@import\b[^;]*(?:https?:)?\/\//i.test(text) ||
      /url\(\s*['"]?(?:https?:)?\/\//i.test(text);
  });
  check('No external CSS imports or URLs', externalCss.length === 0,
    externalCss.length ? externalCss.map(rel).join(', ') : cssFiles.length + ' CSS files inspected');

  const networkPattern = /\b(?:fetch|XMLHttpRequest|WebSocket|EventSource|sendBeacon|navigator\.serviceWorker|import)\s*\(/i;
  const networkHits = jsFiles.filter(function (file) { return networkPattern.test(readText(file)); });
  check('No scripted network calls', networkHits.length === 0,
    networkHits.length ? networkHits.map(rel).join(', ') : jsFiles.length + ' JS files inspected');

  check('No form added', !/<form\b/i.test(html));
  check('No analytics hook added',
    !/(?:google-analytics|googletagmanager|plausible|umami|segment\.io|mixpanel)/i.test(html));
}

run();

console.log('SecretClipping cleaned staged website static check');
console.log('Root: ' + ROOT);
results.forEach(function (result) {
  const detail = result.detail ? ' - ' + result.detail : '';
  console.log((result.ok ? 'PASS' : 'FAIL') + ' ' + result.name + detail);
});

const passed = results.filter(function (result) { return result.ok; }).length;
const failed = results.length - passed;
console.log('');
console.log(passed + '/' + results.length + ' checks passed.');
console.log(failed === 0 ? 'RESULT: PASS' : 'RESULT: FAIL');
if (failed > 0) process.exitCode = 1;
