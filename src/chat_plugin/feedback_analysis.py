"""Bounded, deterministic feedback collection; no model or shell execution.

Callers supply trusted storage roots and one exact transcript path. The CLI takes
PROJECTS_DIR, SESSION_ID, TRANSCRIPT_PATH and optional DAEMON_SESSION_PATH from
the environment, never from generated Python/shell source or command-line flags.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Iterator, Sequence

Finding = dict[str, Any]

MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 64 * 1024
MAX_EVENTS = 20_000
MAX_FINDINGS = 20
MAX_TEXT = 1_000
MAX_QUERIES = 3
MAX_QUERY_LENGTH = 160
MAX_GITHUB_OUTPUT_BYTES = 64 * 1024
GITHUB_TIMEOUT_SECONDS = 15
GITHUB_REPOSITORY = "microsoft/amplifier-distro"

_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_ERROR_EVENTS = {
    "tool:error", "provider:error", "session:error", "execution:error",
    "session:resume_error", "session:spawn_error",
}
_ERROR_NAME = re.compile(r"\b(?:[A-Za-z_]\w*\.)*[A-Z]\w*(?:Error|Exception)\b")
_SEARCHABLE_ERRORS = {
    "TimeoutError", "ConnectionError", "ConnectionResetError", "BrokenPipeError",
    "PermissionError", "FileNotFoundError", "OSError", "IOError", "KeyError",
    "TypeError", "ValueError", "RuntimeError", "ImportError", "ModuleNotFoundError",
    "RateLimitError", "APIError", "APIConnectionError", "APITimeoutError",
    "InternalServerError", "OverloadedError", "AuthenticationError",
}
_HTTP_ERROR = re.compile(r"\b(?:HTTP\s*|status(?:_code)?[=: ]+)(429|5\d\d)\b", re.I)
_FAILURE_PHRASES = (
    "rate limit", "timed out", "timeout", "connection reset", "broken pipe",
    "permission denied", "no space left", "disk full", "failed to resume",
    "failed to spawn", "sse subscriber dropped",
)
_DATA_KEYS = {
    "error", "exception", "type", "error_type", "message", "traceback",
    "stack_trace", "tool", "tool_name", "component", "status", "status_code",
    "is_error", "success",
}
_SECRETS = re.compile(
    r"(?i)(\bBearer\s+)[^\s\"']+|"
    r"(\b(?:api[_-]?key|access[_-]?token|authorization|password|secret)"
    r"\s*[=:]\s*)[^\s,;]+|"
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,})"
)


class FeedbackAnalysisError(ValueError):
    """An observable collection/search failure, with a safe public message."""


def _validate_session_id(session_id: str) -> None:
    if not isinstance(session_id, str) or not _SESSION_ID.fullmatch(session_id):
        raise FeedbackAnalysisError("Invalid session ID")


def _absolute(path: Path) -> Path:
    path = Path(path)
    if ".." in path.parts:
        raise FeedbackAnalysisError("Parent traversal is not allowed")
    return path.absolute()


def _check_file(root: Path, path: Path) -> Path:
    """Reject symlink components and non-regular files beneath a trusted root."""
    try:
        relative = path.relative_to(root)
        if any(parent.is_symlink() for parent in root.parents):
            raise FeedbackAnalysisError("Symlink storage paths are not allowed")
        current = root
        for part in ("", *relative.parts):
            current = current / part
            if current.is_symlink():
                raise FeedbackAnalysisError("Symlink storage paths are not allowed")
        if not root.is_dir() or not stat.S_ISREG(path.stat().st_mode):
            raise FeedbackAnalysisError("Analysis input must be a regular file")
        if not path.resolve(strict=True).is_relative_to(root.resolve(strict=True)):
            raise FeedbackAnalysisError("Analysis input is outside its storage root")
    except (OSError, ValueError) as exc:
        if isinstance(exc, FeedbackAnalysisError):
            raise
        raise FeedbackAnalysisError("Analysis input is unavailable") from None
    return path


def validate_transcript_path(
    projects_dir: Path, session_id: str, transcript_path: Path,
) -> Path:
    """Validate an exact <project>/sessions/<session_id>/transcript.jsonl path."""
    _validate_session_id(session_id)
    root, path = _absolute(projects_dir), _absolute(transcript_path)
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        raise FeedbackAnalysisError("Transcript is outside the projects root") from None
    if len(parts) != 4 or parts[1:] != ("sessions", session_id, "transcript.jsonl"):
        raise FeedbackAnalysisError("Invalid transcript storage layout")
    return _check_file(root, path)


def _bounded_lines(path: Path) -> Iterator[bytes]:
    """Bound reads, including individual JSONL records, before JSON decoding."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INPUT_BYTES:
                raise FeedbackAnalysisError("Analysis input exceeds file limits")
            total = 0
            for index in range(MAX_EVENTS + 1):
                line = stream.readline(MAX_LINE_BYTES + 1)
                if not line:
                    return
                total += len(line)
                if index == MAX_EVENTS or total > MAX_INPUT_BYTES:
                    raise FeedbackAnalysisError("Analysis input exceeds read limits")
                if len(line) > MAX_LINE_BYTES:
                    raise FeedbackAnalysisError("Analysis input exceeds line limits")
                yield line
    except OSError:
        raise FeedbackAnalysisError("Analysis input could not be read") from None


def _text(value: Any, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str):
        return ""
    return _SECRETS.sub(lambda m: (m[1] or m[2] or "") + "[REDACTED]", value)[:limit]


def _invalid_constant(value: str) -> None:
    raise FeedbackAnalysisError("Non-finite numbers are not valid analysis JSON")


def _error_data(value: Any, depth: int = 0) -> Any:
    """Keep bounded error metadata, not prompts, arguments, results or headers."""
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth >= 3:
        return None
    if isinstance(value, list):
        return [_error_data(item, depth + 1) for item in value[:3]]
    if isinstance(value, dict):
        return {
            key: _error_data(item, depth + 1)
            for key, item in value.items() if key in _DATA_KEYS
        }
    return None


def _error_details(data: dict[str, Any]) -> dict[str, Any]:
    raw_error = data.get("error", data.get("exception"))
    error = raw_error if isinstance(raw_error, dict) else {}
    message = _text(
        error.get("message") or (raw_error if isinstance(raw_error, str) else "")
        or data.get("message")
    )
    error_type = _text(
        error.get("type") or error.get("error_type")
        or data.get("error_type") or data.get("type"), 160,
    )
    match = _ERROR_NAME.search(message)
    if not error_type and match:
        error_type = match[0]
    raw_trace = error.get("traceback", error.get("stack_trace", data.get("traceback", [])))
    if isinstance(raw_trace, str):
        raw_trace = raw_trace.splitlines()
    trace = [
        _text(frame, 500) for frame in raw_trace[:3] if isinstance(frame, str)
    ] if isinstance(raw_trace, list) else []
    return {"type": error_type, "message": message, "traceback": trace}


def _record_error(event: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Normalize structured events and explicitly failed persisted tool results."""
    if event.get("role") in ("user", "assistant", "system", "developer"):
        return None
    event_type = event.get("event_type", event.get("event", event.get("type")))
    if isinstance(event_type, str) and event_type in _ERROR_EVENTS:
        data = event.get("event_data", event.get("data", {}))
        if not isinstance(data, dict):
            data = {"error": data} if isinstance(data, str) else {}
        return event_type, data
    if event.get("role") != "tool":
        return None
    content = event.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content, parse_constant=_invalid_constant)
        except (ValueError, RecursionError):
            content = None
    metadata = event.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    data = content if isinstance(content, dict) else {}
    if not (
        data.get("is_error") is True or data.get("success") is False or data.get("error")
        or event.get("is_error") is True or metadata.get("is_error") is True
        or metadata.get("error")
    ):
        return None
    if not data:
        message = event.get("content")
        data = {"error": metadata.get("error") or _text(message)}
    elif metadata.get("error") and not data.get("error"):
        data = {**data, "error": metadata["error"]}
    return "tool:error", data


def read_session_errors(
    projects_dir: Path, session_id: str, transcript_path: Path,
) -> list[Finding]:
    """Read structured infrastructure errors only; conversational records are ignored."""
    path = validate_transcript_path(projects_dir, session_id, transcript_path)
    findings: list[Finding] = []
    for line in _bounded_lines(path):
        if not line.strip():
            continue
        try:
            event = json.loads(line, parse_constant=_invalid_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise FeedbackAnalysisError("Invalid transcript JSON") from None
        if not isinstance(event, dict):
            continue
        normalized = _record_error(event)
        if normalized is None:
            continue
        event_type, data = normalized
        error = _error_details(data)
        finding: Finding = {
            "source": "session",
            "summary": f"{event_type}: {error['message'] or error['type'] or 'Infrastructure error'}",
            "event_type": event_type, "event_data": _error_data(data), "error": error,
            "timestamp": _text(event.get("timestamp"), 80),
        }
        if isinstance(event.get("turn"), int) and not isinstance(event["turn"], bool):
            finding["turn"] = event["turn"]
        findings.append(finding)
        if len(findings) > MAX_FINDINGS:
            raise FeedbackAnalysisError("Too many infrastructure errors")
    return findings


def read_server_errors(daemon_session_path: Path | None, session_id: str) -> list[Finding]:
    """Read only error lines explicitly correlated with this exact session ID."""
    _validate_session_id(session_id)
    if daemon_session_path is None:
        return []
    root = _absolute(daemon_session_path)
    path = root / "serve.log"
    if not root.is_symlink() and not path.is_symlink() and not path.exists():
        return []
    _check_file(root, path)
    correlation = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(session_id)}(?![A-Za-z0-9_-])")
    findings: list[Finding] = []
    for raw in _bounded_lines(path):
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not correlation.search(line):
            continue
        level = re.search(r"\b(ERROR|CRITICAL|WARNING)\b", line)
        http_error = _HTTP_ERROR.search(line)
        if not http_error and not (level and (_ERROR_NAME.search(line) or any(
            phrase in line.casefold() for phrase in _FAILURE_PHRASES
        ))):
            continue
        safe_line = _text(line)
        timestamp = re.search(r"\d{4}-\d\d-\d\d[T ][\d:.]+(?:Z|[+-]\d\d:\d\d)?", line)
        findings.append({
            "source": "server_log", "summary": safe_line,
            "timestamp": timestamp[0] if timestamp else "",
            "log_level": level[0] if level else "ERROR", "log_line": safe_line,
            # No adjacent, uncorrelated lines (which may belong to other sessions).
            "context_lines": [safe_line],
        })
        if len(findings) > MAX_FINDINGS:
            raise FeedbackAnalysisError("Too many server log errors")
    return findings


def _search_queries(findings: list[Finding]) -> list[str]:
    queries: list[str] = []
    for finding in findings:
        error = finding.get("error", {})
        text = " ".join((
            error.get("type", ""), error.get("message", ""),
            finding.get("log_line", ""),
        ))
        # Never transmit custom exception names, private paths or raw messages.
        names = (match[0].rsplit(".", 1)[-1] for match in _ERROR_NAME.finditer(text))
        query = next((name for name in names if name in _SEARCHABLE_ERRORS), "")
        if not query:
            status = _HTTP_ERROR.search(text)
            query = f"HTTP {status[1]}" if status else next(
                (phrase for phrase in _FAILURE_PHRASES if phrase in text.casefold()), "",
            )
        if query and query not in queries:
            queries.append(query[:MAX_QUERY_LENGTH])
        if len(queries) == MAX_QUERIES:
            break
    return queries


async def _github_output(query: str) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            "gh", "issue", "list", "--repo", GITHUB_REPOSITORY,
            "--search", query, "--state", "all", "--limit", "3",
            "--json", "number,title,url,state",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, shell=False,
            limit=MAX_GITHUB_OUTPUT_BYTES + 1,
            env={**os.environ, "GH_HOST": "github.com", "GH_PROMPT_DISABLED": "1"},
        )
    except OSError:
        raise FeedbackAnalysisError("GitHub search could not start") from None

    async def read_output() -> bytes:
        assert process.stdout is not None
        output = bytearray()
        while chunk := await process.stdout.read(
            min(4096, MAX_GITHUB_OUTPUT_BYTES + 1 - len(output)),
        ):
            output.extend(chunk)
            if len(output) > MAX_GITHUB_OUTPUT_BYTES:
                raise FeedbackAnalysisError("GitHub search output exceeds limits")
        if await process.wait() != 0:
            raise FeedbackAnalysisError("GitHub search failed")
        return bytes(output)

    try:
        return await asyncio.wait_for(read_output(), timeout=GITHUB_TIMEOUT_SECONDS)
    except TimeoutError:
        raise FeedbackAnalysisError("GitHub search timed out") from None
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            # Drain/discard bounded chunks after kill: wait() alone can stall
            # when the asyncio pipe buffer is paused after excessive output.
            if process.stdout is not None:
                while await process.stdout.read(4096):
                    pass
            await process.wait()


async def search_github_issues(queries: Sequence[str]) -> list[Finding]:
    """Run a fixed read-only gh command with bounded literal query arguments."""
    if not isinstance(queries, (list, tuple)) or len(queries) > MAX_QUERIES or any(
        not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_LENGTH
        or "\0" in query or query.startswith("-")
        or re.search(r"\b(?:repo|org|user|host):", query, re.I)
        for query in queries
    ):
        raise FeedbackAnalysisError("Invalid GitHub search queries")
    findings: dict[str, Finding] = {}
    ranks = {"low": 0, "medium": 1, "high": 2}
    for query in dict.fromkeys(queries):
        try:
            issues = json.loads(
                await _github_output(query), parse_constant=_invalid_constant,
            )
        except (ValueError, UnicodeError, RecursionError) as exc:
            if isinstance(exc, FeedbackAnalysisError):
                raise
            raise FeedbackAnalysisError("Invalid GitHub search JSON") from None
        if not isinstance(issues, list) or len(issues) > 3:
            raise FeedbackAnalysisError("Invalid GitHub search result shape")
        for issue in issues:
            if not isinstance(issue, dict):
                raise FeedbackAnalysisError("Invalid GitHub issue")
            number, title, url, state = (
                issue.get(k) for k in ("number", "title", "url", "state")
            )
            if (
                not isinstance(number, int) or isinstance(number, bool) or number < 1
                or not isinstance(title, str) or len(title) > 500
                or url != f"https://github.com/{GITHUB_REPOSITORY}/issues/{number}"
                or not isinstance(state, str) or state.casefold() not in ("open", "closed")
            ):
                raise FeedbackAnalysisError("Invalid GitHub issue")
            words = {word for word in re.findall(r"\w+", query.casefold()) if len(word) > 3}
            overlap = words & set(re.findall(r"\w+", title.casefold()))
            confidence = (
                "high" if query.casefold() in title.casefold()
                else "medium" if overlap else "low"
            )
            finding = {
                "source": "github", "summary": f"#{number} - {_text(title, 500)}",
                "title": _text(title, 500),
                "url": url, "state": state.casefold(), "confidence": confidence,
                "relevance": f"Title keyword match for {query!r}; not a verified root-cause match.",
            }
            previous = findings.get(url)
            if previous is None or ranks[confidence] > ranks[previous["confidence"]]:
                findings[url] = finding
    return list(findings.values())


async def collect_feedback_data(
    projects_dir: Path, session_id: str, transcript_path: Path,
    daemon_session_path: Path | None = None,
) -> list[Finding]:
    """Collect bounded local findings then search recognized infrastructure patterns.

    Root/path validation and all local reads finish before any GitHub subprocess.
    Unknown error messages remain local rather than being sent to external search.
    """
    def collect_local() -> list[Finding]:
        findings = read_session_errors(projects_dir, session_id, transcript_path)
        findings.extend(read_server_errors(daemon_session_path, session_id))
        return findings

    # Local reads have byte/record limits. Offloading keeps API cancellation and
    # deadlines responsive; cancelling the await cannot forcibly stop a thread
    # already reading a local file, but it prevents the later GitHub search.
    findings = await asyncio.to_thread(collect_local)
    return findings + await search_github_issues(_search_queries(findings))


def main() -> int:
    """Print one flat JSON array, or a safe error on stderr and nonzero exit."""
    try:
        if len(sys.argv) != 1:
            raise FeedbackAnalysisError("Feedback analysis accepts no command-line arguments")
        required = [os.environ.get(name) for name in ("PROJECTS_DIR", "SESSION_ID", "TRANSCRIPT_PATH")]
        if not all(required):
            raise FeedbackAnalysisError("Feedback analysis environment is incomplete")
        projects, session_id, transcript = required
        assert projects and session_id and transcript
        daemon = os.environ.get("DAEMON_SESSION_PATH")
        findings = asyncio.run(collect_feedback_data(
            Path(projects), session_id, Path(transcript), Path(daemon) if daemon else None,
        ))
        print(json.dumps(findings, ensure_ascii=True, allow_nan=False))
        return 0
    except FeedbackAnalysisError as exc:
        print(f"Feedback analysis failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())