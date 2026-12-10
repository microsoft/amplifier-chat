"""Structural and isolated-browser tests for the feedback analysis lifecycle.

Verifies that index.html passes sessionIdRef to the feedback widget,
and exercises the shipped widget with synthetic fetch responses and timers.
No application server, real session, model, or listener is used.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parent.parent / "src" / "chat_plugin" / "static"
INDEX_HTML = STATIC / "index.html"
WIDGET_JS = STATIC / "feedback-widget.js"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# ===========================================================================
# index.html — sessionIdRef plumbing
# ===========================================================================


class TestIndexSessionIdRef:
    """index.html must declare sessionIdRef and pass it to the widget."""

    def test_sessionIdRef_declared(self):
        src = _read(INDEX_HTML)
        assert "const sessionIdRef = useRef(null);" in src

    def test_sessionIdRef_sync_effect(self):
        """A useEffect syncs sessionId state into sessionIdRef."""
        src = _read(INDEX_HTML)
        assert "sessionIdRef.current = sessionId;" in src
        # Must be in a useEffect with [sessionId] dependency
        assert re.search(
            r"useEffect\(\(\)\s*=>\s*\{\s*sessionIdRef\.current\s*=\s*sessionId;\s*\},\s*\[sessionId\]\)",
            src,
        )

    def test_getSessionId_callback_passed(self):
        """Widget init receives a getSessionId callback returning sessionIdRef.current."""
        src = _read(INDEX_HTML)
        assert "getSessionId" in src
        assert "sessionIdRef.current" in src
        # The init call should contain the getSessionId option
        assert re.search(
            r"getSessionId\s*:\s*function\s*\(\)\s*\{\s*return\s+sessionIdRef\.current;\s*\}",
            src,
        )


# ===========================================================================
# feedback-widget.js — CSS classes
# ===========================================================================


class TestWidgetAnalysisCSS:
    """All analysis CSS classes must be defined in the widget stylesheet."""

    REQUIRED_CLASSES = [
        ".amp-fb-analysis",
        ".amp-fb-analysis-loading",
        ".amp-fb-spinner",
        ".amp-fb-analysis-cancel",
        ".amp-fb-analysis-error",
        ".amp-fb-findings-group",
        ".amp-fb-findings-group-header",
        ".amp-fb-finding",
        ".amp-fb-finding-content",
        ".amp-fb-finding-summary",
        ".amp-fb-finding-detail",
        ".amp-fb-finding-link",
        ".amp-fb-finding-status",
    ]

    def test_all_css_classes_present(self):
        src = _read(WIDGET_JS)
        for cls in self.REQUIRED_CLASSES:
            assert cls in src, f"Missing CSS class: {cls}"

    def test_spinner_keyframes(self):
        src = _read(WIDGET_JS)
        assert "@keyframes amp-fb-spin" in src

    def test_finding_checkbox_style(self):
        src = _read(WIDGET_JS)
        assert ".amp-fb-finding input[type=checkbox]" in src

    def test_finding_detail_pre_style(self):
        src = _read(WIDGET_JS)
        assert ".amp-fb-finding-detail pre" in src

    def test_finding_status_variants(self):
        src = _read(WIDGET_JS)
        # .open and .closed variants
        assert re.search(r"\.amp-fb-finding-status\.open", src)
        assert re.search(r"\.amp-fb-finding-status\.closed", src)

    def test_css_before_reduced_motion(self):
        """Analysis CSS must appear before the reduced-motion media query."""
        src = _read(WIDGET_JS)
        spinner_pos = src.find(".amp-fb-spinner")
        reduced_motion_pos = src.find("prefers-reduced-motion")
        assert spinner_pos != -1 and reduced_motion_pos != -1
        assert spinner_pos < reduced_motion_pos


# ===========================================================================
# feedback-widget.js — extractFindings function
# ===========================================================================


class TestExtractFindings:
    """extractFindings must be defined after buildIssueBody."""

    def test_function_exists(self):
        src = _read(WIDGET_JS)
        assert "function extractFindings" in src

    def test_strips_code_fences(self):
        """Must handle markdown code fences."""
        src = _read(WIDGET_JS)
        # Should reference code fence stripping (```json ... ```)
        assert "```" in src or "replace" in src

    def test_json_parse(self):
        """Must use JSON.parse."""
        src = _read(WIDGET_JS)
        # extractFindings should use JSON.parse on some substring
        fn_start = src.find("function extractFindings")
        assert fn_start != -1
        fn_region = src[fn_start : fn_start + 1200]
        assert "JSON.parse" in fn_region

    def test_returns_empty_on_failure(self):
        """Returns [] on parse failure."""
        src = _read(WIDGET_JS)
        fn_start = src.find("function extractFindings")
        fn_region = src[fn_start : fn_start + 2000]
        assert "[]" in fn_region

    def test_defined_after_buildIssueBody(self):
        src = _read(WIDGET_JS)
        build_pos = src.find("function buildIssueBody")
        extract_pos = src.find("function extractFindings")
        assert build_pos != -1 and extract_pos != -1
        assert extract_pos > build_pos


# ===========================================================================
# feedback-widget.js — Analysis lifecycle in openModal
# ===========================================================================


class TestAnalysisLifecycle:
    """Only the bounded, feedback-specific job API drives analysis."""

    def test_startAnalysis_function(self):
        src = _read(WIDGET_JS)
        assert "function startAnalysis" in src

    def test_startAnalysis_posts_to_analyze(self):
        """startAnalysis calls POST to the feedback/analyze endpoint."""
        src = _read(WIDGET_JS)
        # apiBase is constructed as origin + '/chat/api', then fetch uses apiBase + '/feedback/analyze'
        assert "/feedback/analyze" in src

    def test_no_hidden_session_or_event_stream_lifecycle(self):
        src = _read(WIDGET_JS)
        modal = src[src.index("function openModal"):src.index("/*  Public API")]
        for obsolete in [
            "EventSource", "subscribeToSSE", "analysisSessionId",
            "analysis_session_id", "content_block:delta", "orchestrator:complete",
            "execution:end", "responseText", "extractFindings(", "/events",
            "'/sessions/", "immediate:",
        ]:
            assert obsolete not in modal
        assert "console." not in modal, "Do not log job IDs or analysis payloads"

    def test_cancelAnalysis_function(self):
        src = _read(WIDGET_JS)
        assert "function cancelAnalysis" in src

    def test_job_status_and_cancel_use_feedback_boundary(self):
        src = _read(WIDGET_JS)
        assert "data.analysis_id" in src
        assert "apiBase + '/feedback/analysis/' + encodeURIComponent(jobId)" in src
        assert "method: 'DELETE'" in src
        assert "cache: 'no-store'" in src

    def test_polling_has_fixed_interval_and_total_deadline(self):
        src = _read(WIDGET_JS)
        assert "ANALYSIS_POLL_MS = 500;" in src
        assert "ANALYSIS_TIMEOUT_MS = 120000;" in src
        assert "clearTimeout(analysisPollTimer)" in src
        assert "clearTimeout(analysisDeadlineTimer)" in src

    def test_closeModal_calls_cancelAnalysis(self):
        """Closing the modal cancels local work and best-effort server work."""
        src = _read(WIDGET_JS)
        match = re.search(
            r"function closeModal\(\)\s*\{[^}]*cancelAnalysis\(\)", src, re.DOTALL
        )
        assert match, "closeModal must call cancelAnalysis()"

    def test_openModal_calls_startAnalysis(self):
        """startAnalysis() is called after titleInput.focus() in the openModal body."""
        src = _read(WIDGET_JS)
        focus_pos = src.find("titleInput.focus()")
        # Find the startAnalysis() *call* that appears after focus, not the definition
        start_call_pos = src.find("startAnalysis();", focus_pos)
        assert focus_pos != -1 and start_call_pos != -1
        assert start_call_pos > focus_pos

    def test_updateAnalysisUI_function(self):
        src = _read(WIDGET_JS)
        assert "function updateAnalysisUI" in src

    def test_analysisSection_in_modal(self):
        """analysisSection div is created and added to modal."""
        src = _read(WIDGET_JS)
        assert "analysisSection" in src

    def test_renderFindings_exists(self):
        """renderFindings function must exist in the modal scope."""
        src = _read(WIDGET_JS)
        assert "function renderFindings" in src

    def test_callbacks_guard_generation_and_job_identity(self):
        src = _read(WIDGET_JS)
        assert "generation === analysisGeneration" in src
        assert "jobId === analysisId" in src
        assert "analysisGeneration++" in src
        assert "clearTimeout(findingsTransitionTimer)" in src
        assert "cancelAnimationFrame(findingsAnimationFrame)" in src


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
        if candidate and Path(candidate).is_file():
            return candidate
    if os.environ.get("CHAT_REQUIRE_BROWSER") == "1":
        pytest.fail("Set CHROME_BIN to Chrome/Chromium for widget lifecycle tests")
    pytest.skip("Chrome/Chromium unavailable; set CHAT_REQUIRE_BROWSER=1 to require it")


# Fake only platform boundaries. The complete shipped widget still creates the
# real DOM and handles real button/checkbox events inside a fresh browser profile.
HARNESS = r"""
const assert = (condition, label) => { if (!condition) throw Error(label); };
const requests = [], opened = [], messages = [];
const timers = new Map();
let clock = 0, nextTimer = 0;
window.setTimeout = (callback, delay = 0) => {
  const id = ++nextTimer;
  timers.set(id, {at: clock + delay, callback});
  return id;
};
window.clearTimeout = id => timers.delete(id);
window.requestAnimationFrame = callback => window.setTimeout(callback, 16);
window.cancelAnimationFrame = window.clearTimeout;
window.fetch = (url, options = {}) => new Promise((resolve, reject) => {
  requests.push({url, options, resolve, reject, done: false});
});
window.EventSource = function () { throw Error('Unexpected event stream'); };
window.open = url => opened.push(url);
for (const level of ['log', 'warn', 'error']) {
  console[level] = (...args) => messages.push(args.join(' '));
}
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
const pending = method => requests.filter(r =>
  !r.done && (r.options.method || 'GET') === method);
const take = (method, suffix = '') => {
  const request = pending(method).find(r => r.url.endsWith(suffix));
  assert(request, 'Missing request: ' + method);
  return request;
};
const reply = async (request, body, status = 200) => {
  assert(!request.done, 'Request already settled');
  request.done = true;
  request.resolve({ok: status >= 200 && status < 300, status,
    json: () => Promise.resolve(body)});
  await flush();
};
const reject = async request => {
  request.done = true;
  request.reject(Error('private transport detail'));
  await flush();
};
const tick = async ms => {
  const end = clock + ms;
  let steps = 0;
  while (true) {
    const next = [...timers.entries()]
      .filter(([, timer]) => timer.at <= end)
      .sort((a, b) => a[1].at - b[1].at || a[0] - b[0])[0];
    if (!next) break;
    assert(++steps < 1000, 'Unbounded timer loop');
    clock = next[1].at;
    timers.delete(next[0]);
    next[1].callback();
    await flush();
  }
  clock = end;
  await flush();
};
const A = 'a'.repeat(32), B = 'b'.repeat(32);
const finding = summary => ({source: 'session', summary,
  error: {message: '<img src="https://example.invalid/image" onerror="bad()">' }});
const status = (id, state, findings = []) => ({
  analysis_id: id, status: state, findings, error: null
});
let sessionId = 'synthetic-session';
const trigger = window.AmplifierFeedback.init({
  getSessionId: () => sessionId,
  context: {app: 'test'}
}).trigger;
const modal = () => document.querySelector('.amp-fb-card');
const section = () => modal().querySelector('.amp-fb-analysis');
const action = text => [...modal().querySelectorAll(
  '.amp-fb-analysis-label-row button')].find(button => button.textContent === text);
const close = () => modal().querySelector('.amp-fb-close').click();
const accept = async (id = A) => {
  // Older cancelled requests may still be pending in race tests.
  const request = pending('POST').at(-1);
  assert(request, 'Missing newest POST');
  assert(request.url.endsWith('/chat/api/feedback/analyze'), 'Scoped analyze URL');
  assert(JSON.stringify(JSON.parse(request.options.body)) ===
    JSON.stringify({session_id: sessionId}), 'Only current session ID submitted');
  await reply(request, {analysis_id: id});
  const poll = take('GET', '/feedback/analysis/' + id);
  assert(poll.url.endsWith('/chat/api/feedback/analysis/' + id), 'Scoped job URL');
  assert(poll.options.cache === 'no-store', 'Status must not be cached');
  return poll;
};
const checkPrivate = () => {
  assert(!messages.length, 'No analysis payload or job ID logging');
  assert(!document.body.textContent.includes(A) &&
    !document.body.textContent.includes(B), 'No job IDs in UI');
};
"""


def run_widget(chrome, tmp_path, checks):
    shutil.copyfile(WIDGET_JS, tmp_path / "widget.js")
    page = tmp_path / "check.html"
    page.write_text(
        '<!doctype html><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        'script-src \'self\' \'unsafe-inline\'; style-src \'unsafe-inline\'; '
        'connect-src \'none\'; img-src \'none\'">'
        '<body><pre id="result">pending</pre><script src="widget.js"></script><script>'
        + HARNESS
        + "\n(async () => {\n"
        + checks
        + """
          checkPrivate();
          document.getElementById('result').textContent = JSON.stringify({ok: true});
        })().catch(error => {
          document.getElementById('result').textContent =
            JSON.stringify({error: String(error), stack: error.stack});
        });
        </script>""",
        encoding="utf-8",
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


def test_fast_completion_preserves_checklist_and_issue_body(chrome, tmp_path):
    run_widget(chrome, tmp_path, r"""
      trigger.click();
      const poll = await accept();
      await reply(poll, status(A, 'completed', [
        finding('selected session error'),
        {source: 'server_log', summary: 'excluded server log'},
        {source: 'github', title: 'related issue', confidence: 'medium',
          url: 'https://github.com/example/test/issues/1', status: 'closed'},
        {source: 'github', title: 'low confidence', confidence: 'low'}
      ]));
      await tick(236);
      const boxes = [...section().querySelectorAll('input[type=checkbox]')];
      assert(boxes.length === 3 && boxes.every(box => box.checked),
        'Normalized and filtered findings are selected by default');
      assert(section().querySelector('details'), 'Details still expandable');
      assert(!section().querySelector('img'), 'Finding details escaped as text');
      assert(section().querySelector('.amp-fb-finding-status.closed'),
        'Status normalization preserved');
      boxes[2].checked = false;
      boxes[2].dispatchEvent(new Event('change'));
      const title = document.getElementById('amp-fb-title-input');
      title.value = 'Synthetic feedback';
      title.dispatchEvent(new Event('input'));
      modal().querySelector('.amp-fb-btn-submit').click();
      const body = new URL(opened[0]).searchParams.get('body');
      assert(body.includes('selected session error') && body.includes('related issue'),
        'Selected findings serialized');
      assert(!body.includes('excluded server log') && !body.includes('low confidence'),
        'Unchecked and filtered findings excluded');
      await tick(120000);
      assert(!modal() && timers.size === 0, 'Submission closes and clears timers');
      assert(!requests.some(r => r.options.method === 'DELETE'),
        'Completed jobs are not cancelled');
    """)


def test_serial_polling_and_empty_completion(chrome, tmp_path):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const first = await accept();
      await tick(1500);
      assert(pending('GET').length === 1, 'No overlap while status is pending');
      await reply(first, status(A, 'queued'));
      await tick(499);
      assert(!pending('GET').length, 'Wait before next poll');
      await tick(1);
      await reply(take('GET'), status(A, 'running'));
      await tick(500);
      await reply(take('GET'), status(A, 'completed'));
      assert(section().textContent.includes(
        'No recognized infrastructure errors found in available records'),
        'Empty result describes the limited analysis scope');
      assert(!section().textContent.includes('No issues found'),
        'Empty result must not claim the session is issue-free');
      await tick(120000);
      assert(requests.length === 4 && timers.size === 0, 'Terminal status stops polling');
    """)


def test_hung_post_times_out_and_late_job_is_cancelled(chrome, tmp_path):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const post = take('POST');
      await tick(120000);
      assert(action('Retry') && section().textContent.includes('timed out'),
        'Deadline includes start request');
      assert(timers.size === 0, 'No timeout polling left');
      await reply(post, {analysis_id: A});
      assert(take('DELETE').url.endsWith('/feedback/analysis/' + A),
        'Late start cancelled through scoped API');
      assert(!pending('GET').length && action('Retry'), 'Late start cannot revive UI');
    """)


def test_retry_ignores_old_inflight_status(chrome, tmp_path):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const oldPoll = await accept();
      await tick(120000);
      assert(action('Retry'), 'Hung poll has bounded deadline');
      const cancellation = take('DELETE');
      action('Retry').click();
      const newPoll = await accept(B);
      await reject(cancellation);
      await reply(oldPoll, status(A, 'completed', [finding('stale error')]));
      assert(action('Cancel') && !section().textContent.includes('stale error'),
        'Old status and cancel failure cannot affect retry');
      await reply(newPoll, status(B, 'completed', [finding('current error')]));
      await tick(236);
      assert(section().textContent.includes('current error') &&
        !section().textContent.includes('stale error'), 'Only newest findings rendered');
      assert(timers.size === 0, 'Retry success clears deadline and polling');
    """)


def test_cancel_before_post_and_out_of_order_reopen(chrome, tmp_path):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const oldPost = take('POST');
      action('Cancel').click();
      assert(!section().textContent && timers.size === 0, 'Cancel immediately idle');
      close();
      trigger.click();
      const newPoll = await accept(B);
      await reply(oldPost, {analysis_id: A});
      assert(take('DELETE').url.endsWith('/feedback/analysis/' + A),
        'Cancel targets only late old job');
      assert(pending('GET').length === 1 && take('GET') === newPoll,
        'Old start does not create a poll');
      await reply(newPoll, status(B, 'completed'));
      assert(section().textContent.includes('No recognized infrastructure errors'),
        'Reopened job unaffected');
    """)


def test_cancel_ignores_late_findings_and_failed_delete(chrome, tmp_path):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const poll = await accept();
      action('Cancel').click();
      const deletion = take('DELETE');
      assert(deletion.url.endsWith('/feedback/analysis/' + A), 'Only scoped cancellation');
      await reject(deletion);
      await reply(poll, status(A, 'completed', [finding('cancelled result')]));
      await tick(120000);
      assert(!section().textContent && !action('Cancel') && timers.size === 0,
        'Cancelled UI stays idle without claiming server cancellation succeeded');
      assert(requests.length === 3, 'No further polling or duplicate cancellation');
    """)


@pytest.mark.parametrize("state", ["failed", "cancelled"])
def test_terminal_failure_and_cancellation(chrome, tmp_path, state):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const poll = await accept();
      const terminal = status(A, STATE);
      terminal.error = 'private backend detail ' + A;
      terminal.findings = [finding('not a completed result')];
      await reply(poll, terminal);
      await tick(120000);
      assert(timers.size === 0 && requests.length === 2, 'Terminal job is not polled or deleted');
      assert(!section().textContent.includes('private') &&
        !section().textContent.includes('not a completed result'), 'No partial findings or raw errors');
      assert(STATE === 'failed' ? !!action('Retry') : section().textContent === '',
        'Failure is retryable; cancellation is idle');
    """.replace("STATE", json.dumps(state)))


@pytest.mark.parametrize("phase", ["post_http", "post_network", "get_http", "get_network"])
def test_transport_failure_is_retryable(chrome, tmp_path, phase):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const request = PHASE.startsWith('post') ? take('POST') : await accept();
      if (PHASE.endsWith('http')) {
        await reply(request, {error: 'private backend detail'}, 403);
      } else {
        await reject(request);
      }
      assert(action('Retry') && !action('Cancel'), 'Transport failure is retryable');
      assert(!section().textContent.includes('private'), 'Transport details not exposed');
      assert(timers.size === 0, 'Failure clears timers');
      action('Retry').click();
      const poll = await accept(B);
      await reply(poll, status(B, 'completed'));
      assert(section().textContent.includes('No recognized infrastructure errors'), 'Retry recovers');
    """.replace("PHASE", json.dumps(phase)))


@pytest.mark.parametrize("case", [
    "missing_id", "invalid_id", "wrong_job", "unknown_status", "invalid_findings",
])
def test_malformed_job_response_fails_closed(chrome, tmp_path, case):
    run_widget(chrome, tmp_path, """
      trigger.click();
      if (CASE === 'missing_id' || CASE === 'invalid_id') {
        await reply(take('POST'), CASE === 'missing_id' ?
          {analysis_session_id: A} : {analysis_id: '../unrelated'});
        assert(!pending('GET').length && !pending('DELETE').length,
          'Invalid job ID never used as a request target');
      } else {
        const poll = await accept();
        const data = CASE === 'wrong_job' ? status(B, 'completed') :
          CASE === 'unknown_status' ? status(A, 'mystery') :
          status(A, 'completed', [null]);
        await reply(poll, data);
        assert(take('DELETE').url.endsWith('/feedback/analysis/' + A),
          'Failure cancels only captured owned job');
      }
      assert(action('Retry') && timers.size === 0, 'Malformed response fails without findings');
      assert(!section().querySelector('input'), 'Malformed response cannot become success');
    """.replace("CASE", json.dumps(case)))


@pytest.mark.parametrize("stage", ["post", "poll_timer", "transition", "animation"])
def test_close_invalidates_all_queued_work(chrome, tmp_path, stage):
    run_widget(chrome, tmp_path, """
      trigger.click();
      const oldSection = section();
      let queued;
      if (STAGE !== 'post') {
        const poll = await accept();
        await reply(poll, status(A, STAGE === 'poll_timer' ? 'running' : 'completed',
          [finding('closed result')]));
        if (STAGE === 'animation') await tick(220);
        queued = [...timers.values()].find(t => t.at < 120000);
        assert(queued, 'Expected queued UI or poll callback');
      }
      close();
      assert(!modal() && timers.size === 0, 'Close clears every timer and frame');
      const oldContents = oldSection.innerHTML;
      const oldStyle = oldSection.getAttribute('style');
      if (STAGE === 'post') {
        await reply(take('POST'), {analysis_id: A});
        assert(take('DELETE'), 'Late closed start is cancelled');
      } else {
        queued.callback(); // Even a callback dequeued before close must be harmless.
      }
      await tick(120000);
      assert(oldSection.innerHTML === oldContents &&
        oldSection.getAttribute('style') === oldStyle && !pending('GET').length,
        'Closed form cannot repaint or restart polling');
      const deletes = requests.filter(r => r.options.method === 'DELETE');
      assert(deletes.length === (STAGE === 'post' || STAGE === 'poll_timer' ? 1 : 0),
        'Only active jobs cancelled once');
    """.replace("STAGE", json.dumps(stage)))


def test_no_active_session_skips_analysis(chrome, tmp_path):
    run_widget(chrome, tmp_path, """
      sessionId = null;
      trigger.click();
      assert(section().style.display === 'none', 'No session means no analysis');
      assert(requests.length === 0 && timers.size === 0, 'No job or timer without session');
      close();
    """)
