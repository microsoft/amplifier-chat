"""Daemon behavior must come from its owning distribution, not local copies."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
import tomllib
from unittest.mock import AsyncMock, Mock, call

import pytest


def test_chat_wheel_only_owns_chat_package():
    root = Path(__file__).resolve().parent.parent
    data = tomllib.loads((root / "pyproject.toml").read_text())
    assert data["tool"]["hatch"]["build"]["targets"]["wheel"]["packages"] == [
        "src/chat_plugin"
    ]
    assert not list((root / "src" / "amplifierd").rglob("*.py"))


def make_handle(monkeypatch):
    from amplifierd.state.session_handle import SessionHandle

    monkeypatch.setattr(SessionHandle, "_wire_events", lambda self: None)
    monkeypatch.setattr(SessionHandle, "_wire_display", lambda self: None)
    session = SimpleNamespace(
        session_id="synthetic-session",
        parent_id=None,
        execute=AsyncMock(),
        cleanup=AsyncMock(),
        coordinator=SimpleNamespace(),
    )
    return SessionHandle(
        session=session,
        prepared_bundle=None,
        bundle_name="synthetic",
        event_bus=Mock(),
        working_dir=None,
    )


@pytest.mark.asyncio
async def test_upstream_busy_guard_includes_lock_and_status(monkeypatch):
    from amplifierd.state.session_handle import SessionStatus

    handle = make_handle(monkeypatch)
    assert not handle.is_busy
    async with handle._execute_lock:
        assert handle.status == SessionStatus.IDLE
        assert handle.is_busy
    handle._status = SessionStatus.EXECUTING
    assert handle.is_busy


@pytest.mark.asyncio
async def test_upstream_execution_cancellation_recovers_status(monkeypatch):
    from amplifierd.state.session_handle import SessionStatus

    handle = make_handle(monkeypatch)
    handle.session.execute.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await handle.execute("synthetic prompt")
    assert handle.status == SessionStatus.FAILED
    assert not handle.is_busy


@pytest.mark.asyncio
async def test_upstream_cleanup_finalizes_status_on_cancellation(monkeypatch):
    from amplifierd.state.session_handle import SessionStatus

    handle = make_handle(monkeypatch)
    handle.session.cleanup.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await handle.cleanup()
    assert handle.status == SessionStatus.COMPLETED


@pytest.mark.asyncio
async def test_upstream_shutdown_continues_cleanup_then_propagates_cancel():
    from amplifierd.state.session_manager import SessionManager

    manager = object.__new__(SessionManager)
    manager._sessions = {"first": None, "second": None}
    manager.destroy = AsyncMock(side_effect=[asyncio.CancelledError(), None])
    with pytest.raises(asyncio.CancelledError):
        await manager.shutdown()
    assert manager.destroy.await_args_list == [call("first"), call("second")]


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["execute", "execute_stream", "resume_child_agent"])
async def test_upstream_routes_reject_busy_session_before_execution(monkeypatch, endpoint):
    from fastapi import HTTPException
    from amplifierd.models.agents import SpawnResumeRequest
    from amplifierd.models.sessions import ExecuteRequest
    from amplifierd.routes import agents, sessions

    handle = SimpleNamespace(is_busy=True, execute=AsyncMock())
    module = agents if endpoint == "resume_child_agent" else sessions
    monkeypatch.setattr(module, "_get_handle_or_404", lambda *args: handle)
    request = SimpleNamespace(url=SimpleNamespace(path="/sessions/synthetic/execute"))
    with pytest.raises(HTTPException) as raised:
        if endpoint == "resume_child_agent":
            await agents.resume_child_agent(
                request, "parent", "child", SpawnResumeRequest(instruction="synthetic")
            )
        else:
            await getattr(sessions, endpoint)(
                request, "synthetic", ExecuteRequest(prompt="synthetic")
            )
    assert raised.value.status_code == 409
    handle.execute.assert_not_awaited()
