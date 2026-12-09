"""Exercise the shipped vendor bundle and chat rendering helpers in a browser."""

import html
import json
import os
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).parent.parent
STATIC = ROOT / "src" / "chat_plugin" / "static"


def source_between(start, end):
    source = (STATIC / "index.html").read_text()
    return source[source.index(start):source.index(end, source.index(start))]


@pytest.fixture(scope="module")
def chrome():
    candidates = [
        os.environ.get("CHROME_BIN"),
        shutil.which("chromium"),
        shutil.which("chromium-browser"),
        shutil.which("google-chrome"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    for candidate in candidates:
        if candidate and pathlib.Path(candidate).is_file():
            return candidate
    if os.environ.get("CHAT_REQUIRE_BROWSER") == "1":
        pytest.fail("Set CHROME_BIN to Chrome/Chromium for shipped-bundle tests")
    pytest.skip("Chrome/Chromium unavailable; set CHAT_REQUIRE_BROWSER=1 to require it")


def run_browser(chrome, tmp_path, checks):
    # Only pure helpers are extracted; the app's API/startup code is never run.
    helpers = "\n".join([
        source_between("  function makeId()", "  function getArgPreview("),
        source_between("  function extractDelegateResponse(", "  function getToolStatusIcon("),
        source_between("  const sanitizeHtml =", "  function transcriptToChronoItems("),
        source_between("  function transcriptToChronoItems(", "\n  function "),
    ])
    # A local copy loads exactly the shipped bytes, not a package import.
    shutil.copyfile(STATIC / "vendor.js", tmp_path / "vendor.js")
    page = tmp_path / "check.html"
    page.write_text(
        '<!doctype html><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        'script-src \'self\' \'unsafe-inline\'; img-src \'none\'; connect-src \'none\'">'
        '<script src="vendor.js"></script><body><pre id="result">pending</pre><script>'
        + helpers
        + """
        const assert = (condition, label) => { if (!condition) throw Error(label); };
        const mount = (value) => {
          const node = document.createElement('div');
          preact.render(preact.h('div', { dangerouslySetInnerHTML: { __html: value } }), node);
          return node.firstChild;
        };
        try {
        """
        + checks
        + """
          document.getElementById('result').textContent = JSON.stringify({ok: true});
        } catch (error) {
          document.getElementById('result').textContent = JSON.stringify({error: String(error)});
        }
        </script>"""
    )
    result = subprocess.run(
        [
            chrome, "--headless", "--no-first-run", "--disable-extensions",
            "--disable-background-networking", "--disable-component-update",
            "--disable-sync", "--no-proxy-server",
            f"--user-data-dir={tmp_path / 'profile'}", "--dump-dom", page.as_uri(),
        ],
        capture_output=True, text=True, timeout=30, check=True,
    )
    match = re.search(r'<pre id="result">(.*?)</pre>', result.stdout, re.S)
    assert match, result.stderr[-1000:]
    assert json.loads(html.unescape(match.group(1))) == {"ok": True}


def test_vendor_build_is_locked():
    manifest = json.loads((ROOT / "package.json").read_text())
    lock = json.loads((ROOT / "package-lock.json").read_text())
    for name, version in manifest["devDependencies"].items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", version)
        assert lock["packages"][f"node_modules/{name}"]["version"] == version
    assert "min-release-age=14" in (ROOT / ".npmrc").read_text()
    build = (ROOT / "scripts" / "build-vendor.sh").read_text()
    assert "npm ci" in build
    assert "npx " not in build


def test_shipped_bundle_preserves_html_profile(chrome, tmp_path):
    run_browser(chrome, tmp_path, """
      assert(DOMPurify.isSupported === true, 'shipped sanitizer supported');
      assert(DOMPurify.version === '3.5.0', 'shipped sanitizer version');
      const node = mount(sanitizeHtml(marked.parse(
        '**Hello** [guide](https://example.com/guide)\\n\\n' +
        '| A | B |\\n| - | - |\\n| one | two |\\n\\n```js\\nconst n = 1;\\n```'
      )));
      assert(node.querySelector('strong').textContent === 'Hello', 'strong markup');
      assert(node.querySelector('a').getAttribute('href') === 'https://example.com/guide', 'link');
      assert(node.querySelector('table td').textContent === 'one', 'table');
      assert(node.querySelector('pre code').textContent.includes('const n = 1;'), 'code');
      const filtered = mount(sanitizeHtml(
        '<p data-note="sample" onclick="">note</p><svg><title>diagram</title></svg>' +
        '<iframe title="sample"></iframe><form><input name="sample"></form>'
      ));
      assert(filtered.querySelector('p').textContent === 'note', 'safe text');
      assert(!filtered.querySelector('p').hasAttribute('onclick'), 'event attribute removed');
      assert(!filtered.querySelector('svg,iframe'), 'HTML profile only');
    """)


@pytest.mark.parametrize("replacement", [
    "delete window.DOMPurify",
    "window.DOMPurify = null",
    "window.DOMPurify = {isSupported: false, sanitize: () => {throw Error('unused')}}",
    "window.DOMPurify = {isSupported: true}",
    "window.DOMPurify = {isSupported: true, sanitize: () => {throw Error('sample')}}",
    "window.DOMPurify = {isSupported: true, sanitize: () => ({})}",
])
def test_unavailable_sanitizer_displays_text(chrome, tmp_path, replacement):
    run_browser(chrome, tmp_path, replacement + """
      const input = '<p title="sample">text &amp; more</p>';
      const node = mount(sanitizeHtml(input));
      assert(node.children.length === 0, 'text-only fallback');
      assert(node.textContent === input, 'original text preserved');
    """)


def test_model_tool_and_incremental_rendering(chrome, tmp_path):
    run_browser(chrome, tmp_path, """
      const sample = '**Sample** <iframe title="sample"></iframe>';
      const check = (value, label) => {
        const node = mount(value);
        assert(node.querySelector('strong')?.textContent === 'Sample', label + ' formatting');
        assert(!node.querySelector('iframe'), label + ' profile');
      };
      for (const content of [sample, [{type: 'text', text: sample}]]) {
        check(transcriptToChronoItems([{role: 'assistant', content}])[0].htmlContent, 'model');
      }
      check(extractDelegateResponse({
        toolName: 'delegate', result: JSON.stringify({response: sample})
      }).htmlContent, 'delegate');
      check(formatToolResult({
        toolName: 'web_search', result: {results: [{title: sample, url: 'https://example.com'}]}
      }).htmlContent, 'tool');
      for (let end = 1; end <= sample.length; end++) {
        const node = mount(sanitizeHtml(marked.parse(sample.slice(0, end))));
        assert(!node.querySelector('iframe'), 'incremental profile');
      }
      check(sanitizeHtml(marked.parse(sample)), 'final');
    """)