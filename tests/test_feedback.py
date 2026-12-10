"""Synthetic API checks for bounded deterministic feedback jobs."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from chat_plugin import feedback


def make_app(projects_dir=None):
    app = FastAPI()
    app.include_router(feedback.create_feedback_routes(projects_dir, None))
    return app


def transcript(root, session_id="sess-123"):
    path = root / "project" / "sessions" / session_id / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"role": "user", "content": "ordinary text"}) + "\n")
    return path


def test_find_transcript_path(tmp_path):
    path = transcript(tmp_path)
    assert feedback._find_transcript_path(tmp_path, "sess-123") == path
    assert feedback._find_transcript_path(tmp_path, "missing") is None
    assert feedback._find_transcript_path(None, "sess-123") is None


def test_find_transcript_rejects_symlink(tmp_path):
    outside = tmp_path / "outside"
    path = transcript(outside)
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "project").symlink_to(path.parents[2], target_is_directory=True)
    assert feedback._find_transcript_path(projects, "sess-123") is None


def test_missing_config_invalid_id_and_missing_session(tmp_path):
    with TestClient(make_app()) as client:
        assert client.post("/chat/api/feedback/analyze", json={"session_id": "sess-123"}).status_code == 503
    with TestClient(make_app(tmp_path)) as client:
        for value in ("../outside", "a/b", "a\n", "x" * 129, ""):
            assert client.post("/chat/api/feedback/analyze", json={"session_id": value}).status_code == 422
        assert client.post("/chat/api/feedback/analyze", json={}).status_code == 422
        assert client.post("/chat/api/feedback/analyze", json={"session_id": "missing"}).status_code == 404
        assert client.get("/chat/api/feedback/analysis/missing").status_code == 404
        assert client.delete("/chat/api/feedback/analysis/missing").status_code == 404


@pytest.mark.asyncio
async def test_completion_fetchable_without_session_or_sse(tmp_path):
    path = transcript(tmp_path)
    findings = [{"source": "session", "summary": "ConnectionError"}]
    collect = AsyncMock(return_value=findings)
    with patch.object(feedback, "collect_feedback_data", collect):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(tmp_path)), base_url="http://test") as client:
            response = await client.post("/chat/api/feedback/analyze", json={"session_id": "sess-123"}, headers={"Host": "untrusted.example"})
            assert response.status_code == 200
            assert set(response.json()) == {"analysis_id"}
            analysis_id = response.json()["analysis_id"]
            assert len(analysis_id) == 32
            await asyncio.sleep(0)
            for _ in range(2):
                result = await client.get(f"/chat/api/feedback/analysis/{analysis_id}")
                assert result.json()["status"] == "completed"
                assert result.json()["findings"] == findings
                assert result.json()["error"] is None
            assert (await client.delete(f"/chat/api/feedback/analysis/{analysis_id}")).json()["status"] == "completed"
    collect.assert_awaited_once_with(tmp_path, "sess-123", path, None)
    # This app deliberately has no daemon SessionManager or /sessions routes.


@pytest.mark.asyncio
async def test_empty_success_and_failure_are_distinct(tmp_path, caplog):
    transcript(tmp_path)
    secret = "synthetic-secret-not-for-logs"
    collect = AsyncMock(side_effect=[[], feedback.FeedbackAnalysisError(secret)])
    with patch.object(feedback, "collect_feedback_data", collect):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(tmp_path)), base_url="http://test") as client:
            results = []
            for _ in range(2):
                result = await client.post("/chat/api/feedback/analyze", json={"session_id": "sess-123"})
                await asyncio.sleep(0)
                results.append((await client.get("/chat/api/feedback/analysis/" + result.json()["analysis_id"])).json())
    assert results[0]["status"] == "completed" and results[0]["findings"] == []
    assert results[1]["status"] == "failed" and results[1]["error"]
    assert results[1]["findings"] == []
    assert secret not in json.dumps(results) + caplog.text


@pytest.mark.asyncio
async def test_cancel_only_owned_job(tmp_path):
    transcript(tmp_path)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def collect(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    unrelated = asyncio.create_task(asyncio.Event().wait())
    try:
        with patch.object(feedback, "collect_feedback_data", collect):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_app(tmp_path)), base_url="http://test") as client:
                result = await client.post("/chat/api/feedback/analyze", json={"session_id": "sess-123"})
                await started.wait()
                uri = "/chat/api/feedback/analysis/" + result.json()["analysis_id"]
                assert (await client.get(uri)).json()["status"] == "running"
                response = await client.delete(uri)
                assert response.json()["status"] == "cancelled"
                assert response.json()["findings"] == []
                assert cancelled.is_set() and not unrelated.done()
                assert (await client.delete(uri)).json()["status"] == "cancelled"
    finally:
        unrelated.cancel()
        await asyncio.gather(unrelated, return_exceptions=True)


@pytest.mark.asyncio
async def test_capacity_timeout_and_expiration(tmp_path, monkeypatch):
    path = transcript(tmp_path)
    monkeypatch.setattr(feedback, "MAX_ACTIVE_ANALYSES", 1)
    monkeypatch.setattr(feedback, "ANALYSIS_TIMEOUT_SECONDS", 0.01)
    started = asyncio.Event()

    async def collect(*_args):
        started.set()
        await asyncio.Event().wait()

    store = feedback._AnalysisJobs()
    with patch.object(feedback, "collect_feedback_data", collect):
        job = store.start(tmp_path, "sess-123", path, None)
        await started.wait()
        with pytest.raises(feedback.HTTPException) as error:
            store.start(tmp_path, "sess-123", path, None)
        assert error.value.status_code == 429
        await job.task
    assert job.status == "failed" and job.error
    job.finished_at -= feedback.ANALYSIS_TTL_SECONDS
    with pytest.raises(feedback.HTTPException) as error:
        store.get(job.analysis_id)
    assert error.value.status_code == 404
    await store.close()


@pytest.mark.asyncio
async def test_prestart_cancel_and_retained_bound(tmp_path, monkeypatch):
    path = transcript(tmp_path)
    store = feedback._AnalysisJobs()
    with patch.object(feedback, "collect_feedback_data", AsyncMock(return_value=[])) as collect:
        job = store.start(tmp_path, "sess-123", path, None)
        await store.cancel(job)
        assert job.status == "cancelled" and job.finished_at is not None
        collect.assert_not_awaited()
        monkeypatch.setattr(feedback, "MAX_RETAINED_ANALYSES", 1)
        with pytest.raises(feedback.HTTPException) as error:
            store.start(tmp_path, "sess-123", path, None)
        assert error.value.status_code == 429
    await store.close()


@pytest.mark.asyncio
async def test_deadline_applies_during_local_collection(tmp_path, monkeypatch):
    import threading
    from chat_plugin import feedback_analysis

    path = transcript(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    search = AsyncMock(return_value=[])

    def slow_reader(*_args):
        entered.set()
        try:
            assert release.wait(2)
            return []
        finally:
            finished.set()

    monkeypatch.setattr(feedback_analysis, "read_session_errors", slow_reader)
    monkeypatch.setattr(feedback_analysis, "search_github_issues", search)
    monkeypatch.setattr(feedback, "ANALYSIS_TIMEOUT_SECONDS", 0.05)
    store = feedback._AnalysisJobs()
    job = store.start(tmp_path, "sess-123", path, None)
    try:
        await asyncio.wait_for(job.task, timeout=1)
        assert entered.is_set() and not finished.is_set()
        assert job.status == "failed" and job.error
        search.assert_not_awaited()
    finally:
        release.set()
        async with asyncio.timeout(1):
            while not finished.is_set():
                await asyncio.sleep(0.001)
        await store.close()
    search.assert_not_awaited()


def test_shutdown_cancels_jobs(tmp_path):
    transcript(tmp_path)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def collect(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with patch.object(feedback, "collect_feedback_data", collect):
        with TestClient(make_app(tmp_path)) as client:
            assert client.post("/chat/api/feedback/analyze", json={"session_id": "sess-123"}).status_code == 200
        assert started.is_set() and cancelled.is_set()
