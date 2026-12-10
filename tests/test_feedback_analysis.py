"""Synthetic regression tests for deterministic feedback collection."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from chat_plugin import feedback_analysis as analysis


def transcript(tmp_path: Path, records: list) -> tuple[Path, Path]:
    root = tmp_path / "projects"
    path = root / "project" / "sessions" / "session-123" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return root, path


def error_event(message="ConnectionResetError: connection reset", **data):
    return {
        "event": "tool:error", "timestamp": "2026-12-10T12:00:00Z", "turn": 7,
        "data": {"error": {"type": "ConnectionResetError", "message": message}, **data},
    }


class Process:
    """In-memory child streams: tests never invoke gh, a shell or the network."""

    def __init__(self, output=b"[]", exit_code=0):
        self.stdout = asyncio.StreamReader()
        if output is not None:
            self.stdout.feed_data(output)
            self.stdout.feed_eof()
        self.returncode = None
        self.exit_code = exit_code
        self.killed = False
        self.waited = False

    async def wait(self):
        self.waited = True
        self.returncode = -9 if self.killed else self.exit_code
        return self.returncode

    def kill(self):
        self.killed = True
        self.stdout.feed_eof()


@pytest.fixture(autouse=True)
def no_external_process(monkeypatch):
    spawn = AsyncMock(side_effect=AssertionError("Unexpected subprocess"))
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", spawn)
    return spawn


def issue(number=42, title="ConnectionResetError during streaming", **overrides):
    return {
        "number": number, "title": title,
        "url": f"https://github.com/microsoft/amplifier-distro/issues/{number}",
        "state": "OPEN", **overrides,
    }


def test_structured_errors_keep_ui_shape_without_conversation_or_secrets(tmp_path):
    event = error_event(
        "ConnectionResetError api_key=synthetic-secret Bearer synthetic-token",
        tool_name="delegate", arguments={"prompt": "private tool arguments"},
        headers={"Authorization": "private header"}, content="private result",
    )
    event["data"]["error"]["traceback"] = ["frame1", "frame2", "frame3", "frame4"]
    root, path = transcript(tmp_path, [
        {"role": "user", "content": "private user", **error_event()},
        {"role": "assistant", "content": "private assistant", **error_event()},
        {"event": "tool:post", "data": {"content": "private success"}},
        event,
        {"type": "provider:error", "event_data": {"error": "HTTP 429"}},
    ])
    result = analysis.read_session_errors(root, "session-123", path)
    assert len(result) == 2
    finding = result[0]
    assert finding["source"] == "session"
    assert finding["event_type"] == "tool:error"
    assert finding["turn"] == 7
    assert finding["timestamp"] == "2026-12-10T12:00:00Z"
    assert finding["error"]["type"] == "ConnectionResetError"
    assert finding["error"]["traceback"] == ["frame1", "frame2", "frame3"]
    assert finding["event_data"]["tool_name"] == "delegate"
    serialized = json.dumps(result)
    assert "[REDACTED]" in serialized
    for secret in ("private", "synthetic-secret", "synthetic-token", "frame4"):
        assert secret not in serialized


def test_persisted_tool_message_errors_only(tmp_path):
    failure = {"success": False, "error": {"type": "TimeoutError", "message": "timed out"}}
    root, path = transcript(tmp_path, [
        {"role": "tool", "content": json.dumps(failure), "tool_call_id": "call-1"},
        {"role": "tool", "is_error": True, "content": "PermissionError: denied"},
        {"role": "tool", "metadata": {"error": "BrokenPipeError"}, "content": None},
        {"role": "tool", "metadata": {"error": "KeyError"}, "content": {"result": "private"}},
        {"role": "tool", "content": json.dumps({"success": True, "result": "private"})},
        {"role": "tool", "content": "private successful text mentioning TimeoutError"},
        {"role": "user", "content": [{"type": "tool_result", **failure}]},
    ])
    result = analysis.read_session_errors(root, "session-123", path)
    assert [item["error"]["type"] for item in result] == [
        "TimeoutError", "PermissionError", "BrokenPipeError", "KeyError",
    ]
    assert all(item["source"] == "session" for item in result)
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("session_id", ["../escape", "/absolute", "a/b", "", "x" * 129, "x\n"])
@pytest.mark.asyncio
async def test_invalid_session_id_rejected_before_search(tmp_path, session_id, no_external_process):
    root, path = transcript(tmp_path, [error_event()])
    with pytest.raises(analysis.FeedbackAnalysisError, match="session ID"):
        await analysis.collect_feedback_data(root, session_id, path)
    no_external_process.assert_not_called()


@pytest.mark.parametrize("kind", ["outside", "wrong-session", "wrong-name", "parent", "directory", "fifo"])
@pytest.mark.asyncio
async def test_path_policy_before_search(tmp_path, kind, no_external_process):
    root, path = transcript(tmp_path, [error_event()])
    if kind == "outside":
        root = tmp_path / "unrelated-root"
    elif kind == "wrong-session":
        path = path.parent.parent / "session-other" / path.name
    elif kind == "wrong-name":
        path = path.with_name("events.jsonl")
    elif kind == "parent":
        path = path.parent / ".." / "session-123" / path.name
    elif kind == "directory":
        path.unlink()
        path.mkdir()
    elif kind == "fifo":
        path.unlink()
        os.mkfifo(path)
    with pytest.raises(analysis.FeedbackAnalysisError):
        await analysis.collect_feedback_data(root, "session-123", path)
    no_external_process.assert_not_called()


@pytest.mark.parametrize("part", ["root", "project", "sessions", "session", "file"])
def test_symlinks_rejected(tmp_path, part):
    root, path = transcript(tmp_path, [])
    target = {
        "root": root, "project": root / "project",
        "sessions": path.parent.parent, "session": path.parent, "file": path,
    }[part]
    real = target.with_name(target.name + "-real")
    target.rename(real)
    target.symlink_to(real, target_is_directory=real.is_dir())
    with pytest.raises(analysis.FeedbackAnalysisError, match="Symlink"):
        analysis.validate_transcript_path(root, "session-123", path)


@pytest.mark.parametrize("kind", [
    "json", "encoding", "line", "file", "events", "findings", "depth", "non-finite",
])
def test_bounded_malformed_transcript_is_observable(tmp_path, monkeypatch, kind):
    root, path = transcript(tmp_path, [])
    if kind == "json":
        path.write_text('{"event":')
    elif kind == "encoding":
        path.write_bytes(b"\xff\n")
    elif kind == "line":
        monkeypatch.setattr(analysis, "MAX_LINE_BYTES", 16)
        path.write_text(" " * 17)
    elif kind == "file":
        monkeypatch.setattr(analysis, "MAX_INPUT_BYTES", 16)
        path.write_text(" " * 17)
    elif kind == "events":
        monkeypatch.setattr(analysis, "MAX_EVENTS", 2)
        path.write_text("{}\n" * 3)
    elif kind == "findings":
        monkeypatch.setattr(analysis, "MAX_FINDINGS", 1)
        path.write_text((json.dumps(error_event()) + "\n") * 2)
    elif kind == "depth":
        path.write_text("[" * 1500 + "]" * 1499)
    else:
        path.write_text('{"event":"tool:error","data":{"status":NaN}}')
    with pytest.raises(analysis.FeedbackAnalysisError):
        analysis.read_session_errors(root, "session-123", path)


def test_error_metadata_is_bounded_and_json_serializable(tmp_path):
    root, path = transcript(tmp_path, [
        error_event("x" * 2000, status=float("inf"), error_type="y" * 2000),
    ])
    # A syntactically valid JSON number may overflow the Python float range.
    path.write_text(path.read_text().replace("Infinity", "1e999"))
    finding = analysis.read_session_errors(root, "session-123", path)[0]
    assert len(finding["error"]["message"]) == analysis.MAX_TEXT
    assert finding["event_data"]["status"] is None
    assert len(finding["event_data"]["error_type"]) == analysis.MAX_TEXT
    json.dumps(finding, allow_nan=False)


def test_server_log_only_exact_correlated_error_lines(tmp_path):
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    (daemon / "serve.log").write_text(
        "ERROR session-other ConnectionResetError private-other\n"
        "INFO session-123 successful connection\n"
        "ERROR session-123-suffix PermissionError wrong-session\n"
        "ERROR 2026-12-10T12:00:00Z session=session-123 BrokenPipeError password=synthetic\n"
        "INFO session-123 private-surrounding-line\n"
    )
    result = analysis.read_server_errors(daemon, "session-123")
    assert len(result) == 1
    assert result[0]["source"] == "server_log"
    assert result[0]["timestamp"] == "2026-12-10T12:00:00Z"
    assert result[0]["context_lines"] == [result[0]["log_line"]]
    assert "synthetic" not in json.dumps(result)
    assert "private" not in json.dumps(result)
    assert analysis.read_server_errors(tmp_path / "missing", "session-123") == []


@pytest.mark.asyncio
async def test_invalid_server_log_validated_before_gh(tmp_path, no_external_process):
    root, path = transcript(tmp_path, [error_event()])
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    (daemon / "serve.log").symlink_to(path)
    with pytest.raises(analysis.FeedbackAnalysisError):
        await analysis.collect_feedback_data(root, "session-123", path, daemon)
    no_external_process.assert_not_called()


@pytest.mark.asyncio
async def test_hostile_queries_are_literal_single_arguments(monkeypatch, tmp_path):
    marker = tmp_path / "must-not-exist"
    queries = [
        f'"quoted"; touch {marker}',
        f"`touch {marker}`",
        f"$(touch {marker})\n$HOME 'quotes'",
    ]
    calls = []

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return Process()

    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("GH_HOST", "attacker.invalid")
    assert await analysis.search_github_issues(queries) == []
    for query, (args, kwargs) in zip(queries, calls):
        assert args == (
            "gh", "issue", "list", "--repo", "microsoft/amplifier-distro",
            "--search", query, "--state", "all", "--limit", "3",
            "--json", "number,title,url,state",
        )
        assert kwargs["shell"] is False
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        assert kwargs["stderr"] == asyncio.subprocess.DEVNULL
        assert kwargs["env"]["GH_HOST"] == "github.com"
        assert kwargs["env"]["GH_PROMPT_DISABLED"] == "1"
    assert not marker.exists()


@pytest.mark.parametrize("queries", [
    ["x"] * 4, ["x" * 161], [""], ["--repo attacker/repo"],
    ["repo:attacker/repo"], ["org:attacker"], ["hello\0world"], [None], "one",
])
@pytest.mark.asyncio
async def test_invalid_queries_rejected_before_subprocess(queries, no_external_process):
    with pytest.raises(analysis.FeedbackAnalysisError):
        await analysis.search_github_issues(queries)
    no_external_process.assert_not_called()


@pytest.mark.asyncio
async def test_collection_queries_are_deduplicated_private_data_free(tmp_path, monkeypatch):
    root, path = transcript(tmp_path, [
        error_event("ConnectionResetError at /private/company/password.txt $SECRET"),
        error_event("ConnectionResetError again"),
        {"event": "provider:error", "data": {"error": "InternalCompanyError private"}},
        {"event": "provider:error", "data": {"error": "HTTP 529 api_key=private"}},
        {"event": "session:error", "data": {"error": "failed to resume /private/path"}},
        {"event": "tool:error", "data": {"error": "PermissionError"}},
    ])
    queries = []

    async def output(query):
        queries.append(query)
        return b"[]"

    monkeypatch.setattr(analysis, "_github_output", output)
    result = await analysis.collect_feedback_data(root, "session-123", path)
    assert len(result) == 6
    assert queries == ["ConnectionResetError", "HTTP 529", "failed to resume"]


@pytest.mark.asyncio
async def test_no_errors_or_unrecognized_errors_make_no_gh_call(tmp_path, no_external_process):
    root, path = transcript(tmp_path, [{"role": "user", "content": "TimeoutError"}])
    assert await analysis.collect_feedback_data(root, "session-123", path) == []
    path.write_text(json.dumps({"event": "tool:error", "data": {"error": "private custom failure"}}))
    assert len(await analysis.collect_feedback_data(root, "session-123", path)) == 1
    no_external_process.assert_not_called()


@pytest.mark.asyncio
async def test_github_shape_state_confidence_and_dedup(monkeypatch):
    responses = [
        [issue(), issue(43, "Connection issue"), issue(44, "Unrelated")],
        [issue()],
    ]
    spawn = AsyncMock(side_effect=[Process(json.dumps(items).encode()) for items in responses])
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", spawn)
    result = await analysis.search_github_issues(["ConnectionResetError", "Connection issue"])
    assert len(result) == 3
    assert result[0] == {
        "source": "github", "summary": "#42 - ConnectionResetError during streaming",
        "title": "ConnectionResetError during streaming",
        "url": issue()["url"], "state": "open", "confidence": "high",
        "relevance": "Title keyword match for 'ConnectionResetError'; not a verified root-cause match.",
    }
    assert [finding["confidence"] for finding in result] == ["high", "low", "low"]


@pytest.mark.asyncio
async def test_local_collection_yields_and_cancellation_prevents_search(tmp_path, monkeypatch):
    import threading

    root, path = transcript(tmp_path, [])
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    search = AsyncMock(return_value=[])

    def slow_reader(*_args):
        entered.set()
        try:
            assert release.wait(2), "Synthetic reader was not released"
            return [{"error": {"type": "TimeoutError", "message": ""}}]
        finally:
            finished.set()

    monkeypatch.setattr(analysis, "read_session_errors", slow_reader)
    monkeypatch.setattr(analysis, "search_github_issues", search)
    task = asyncio.create_task(analysis.collect_feedback_data(root, "session-123", path))
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(0.001)
        assert not task.done() and not finished.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        search.assert_not_awaited()
    finally:
        release.set()
        async with asyncio.timeout(1):
            while not finished.is_set():
                await asyncio.sleep(0.001)
        await asyncio.gather(task, return_exceptions=True)
    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_title_overlap_is_only_medium_confidence(monkeypatch):
    process = Process(json.dumps([issue(title="Streaming connection timeout")]).encode())
    monkeypatch.setattr(
        analysis.asyncio, "create_subprocess_exec", AsyncMock(return_value=process),
    )
    result = await analysis.search_github_issues(["connection reset"])
    assert result[0]["confidence"] == "medium"
    assert "not a verified root-cause" in result[0]["relevance"]


@pytest.mark.parametrize("output", [
    b"not-json", b'{}', b'[null]', b'[{"number": 1}]', b"\xff",
    json.dumps([issue(url="https://attacker.invalid")]).encode(),
    json.dumps([issue(state="UNKNOWN")]).encode(),
    json.dumps([issue(number=True)]).encode(),
    json.dumps([issue()] * 4).encode(),
])
@pytest.mark.asyncio
async def test_invalid_github_output_is_observable(monkeypatch, output):
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", AsyncMock(return_value=Process(output)))
    with pytest.raises(analysis.FeedbackAnalysisError):
        await analysis.search_github_issues(["TimeoutError"])


@pytest.mark.asyncio
async def test_oversized_gh_output_kills_and_reaps_child(monkeypatch):
    monkeypatch.setattr(analysis, "MAX_GITHUB_OUTPUT_BYTES", 16)
    process = Process(b" " * 17)
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(analysis.FeedbackAnalysisError, match="exceeds"):
        await analysis.search_github_issues(["TimeoutError"])
    assert process.killed and process.waited


@pytest.mark.asyncio
async def test_gh_failure_does_not_disclose_stderr_or_environment(monkeypatch):
    monkeypatch.setenv("SYNTHETIC_SECRET", "must-not-be-logged")
    spawn = AsyncMock(side_effect=OSError("must-not-be-logged"))
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(analysis.FeedbackAnalysisError, match="could not start") as error:
        await analysis.search_github_issues(["TimeoutError"])
    assert "must-not-be-logged" not in str(error.value)
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", AsyncMock(return_value=Process(exit_code=1)))
    with pytest.raises(analysis.FeedbackAnalysisError, match="search failed"):
        await analysis.search_github_issues(["TimeoutError"])


@pytest.mark.asyncio
async def test_timeout_and_cancellation_reap_child(monkeypatch):
    process = Process(output=None)
    monkeypatch.setattr(analysis, "GITHUB_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(analysis.FeedbackAnalysisError, match="timed out"):
        await analysis.search_github_issues(["TimeoutError"])
    assert process.killed and process.waited

    started = asyncio.Event()
    process = Process(output=None)

    async def spawn(*args, **kwargs):
        started.set()
        return process

    monkeypatch.setattr(analysis.asyncio, "create_subprocess_exec", spawn)
    task = asyncio.create_task(analysis.search_github_issues(["TimeoutError"]))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert process.killed and process.waited


def test_cli_environment_only_flat_json_and_safe_failure(tmp_path, monkeypatch, capsys):
    root, path = transcript(tmp_path, [])
    monkeypatch.setattr(analysis.sys, "argv", ["feedback_analysis"])
    monkeypatch.setenv("PROJECTS_DIR", str(root))
    monkeypatch.setenv("SESSION_ID", "session-123")
    monkeypatch.setenv("TRANSCRIPT_PATH", str(path))
    monkeypatch.delenv("DAEMON_SESSION_PATH", raising=False)
    assert analysis.main() == 0
    assert capsys.readouterr().out == "[]\n"
    monkeypatch.setenv("SESSION_ID", "$(private secret)")
    assert analysis.main() == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == "Feedback analysis failed: Invalid session ID\n"
    monkeypatch.delenv("TRANSCRIPT_PATH")
    assert analysis.main() == 1
    assert "environment is incomplete" in capsys.readouterr().err
    monkeypatch.setattr(analysis.sys, "argv", ["feedback_analysis", "--repo", "attacker/repo"])
    assert analysis.main() == 1
    assert "no command-line arguments" in capsys.readouterr().err