"""Bounded feedback analysis jobs with no model session or general-purpose tools."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator

from chat_plugin.feedback_analysis import (
    FeedbackAnalysisError,
    collect_feedback_data,
    validate_transcript_path,
)
from chat_plugin.session_history import VALID_SESSION_ID_RE

logger = logging.getLogger(__name__)

MAX_ACTIVE_ANALYSES = 4
MAX_RETAINED_ANALYSES = 32
ANALYSIS_TTL_SECONDS = 15 * 60
ANALYSIS_TIMEOUT_SECONDS = 90
AnalysisStatus = Literal["queued", "running", "completed", "failed", "cancelled"]


class AnalyzeRequest(BaseModel):
    session_id: str

    @field_validator("session_id")
    @classmethod
    def validate_session_id(cls, value: str) -> str:
        if len(value) > 128 or not VALID_SESSION_ID_RE.fullmatch(value):
            raise ValueError("Invalid session ID")
        return value


class AnalyzeResponse(BaseModel):
    analysis_id: str


class AnalysisResponse(BaseModel):
    analysis_id: str
    status: AnalysisStatus
    findings: list[dict[str, Any]]
    error: str | None = None


@dataclass
class _AnalysisJob:
    analysis_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: AnalysisStatus = "queued"
    findings: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    finished_at: float | None = None
    task: asyncio.Task[None] | None = None

    def response(self) -> AnalysisResponse:
        return AnalysisResponse(
            analysis_id=self.analysis_id,
            status=self.status,
            findings=self.findings if self.status == "completed" else [],
            error=self.error,
        )


def _find_transcript_path(projects_dir: Path | None, session_id: str) -> Path | None:
    """Locate only a regular, contained transcript in the configured projects root."""
    if projects_dir is None or not projects_dir.is_dir():
        return None
    for slug_dir in projects_dir.iterdir():
        candidate = slug_dir / "sessions" / session_id / "transcript.jsonl"
        if not candidate.exists():
            continue
        try:
            return validate_transcript_path(projects_dir, session_id, candidate)
        except (FeedbackAnalysisError, OSError, ValueError):
            continue
    return None


class _AnalysisJobs:
    """Per-router, process-local jobs. No daemon session or tool dispatcher is used."""

    def __init__(self) -> None:
        self.jobs: dict[str, _AnalysisJob] = {}

    def expire(self) -> None:
        now = time.monotonic()
        expired = [
            key for key, job in self.jobs.items()
            if job.finished_at is not None
            and now - job.finished_at >= ANALYSIS_TTL_SECONDS
        ]
        for key in expired:
            del self.jobs[key]

    def get(self, analysis_id: str) -> _AnalysisJob:
        self.expire()
        job = self.jobs.get(analysis_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Analysis not found or expired")
        return job

    def start(
        self,
        projects_dir: Path,
        session_id: str,
        transcript_path: Path,
        daemon_session_path: str | None,
    ) -> _AnalysisJob:
        self.expire()
        active = sum(job.status in ("queued", "running") for job in self.jobs.values())
        if active >= MAX_ACTIVE_ANALYSES or len(self.jobs) >= MAX_RETAINED_ANALYSES:
            raise HTTPException(status_code=429, detail="Analysis capacity reached; retry later")
        job = _AnalysisJob()
        self.jobs[job.analysis_id] = job
        job.task = asyncio.create_task(
            self.run(job, projects_dir, session_id, transcript_path, daemon_session_path),
            name="chat-feedback-analysis",
        )
        return job

    async def run(
        self,
        job: _AnalysisJob,
        projects_dir: Path,
        session_id: str,
        transcript_path: Path,
        daemon_session_path: str | None,
    ) -> None:
        job.status = "running"
        try:
            async with asyncio.timeout(ANALYSIS_TIMEOUT_SECONDS):
                findings = await collect_feedback_data(
                    projects_dir,
                    session_id,
                    transcript_path,
                    Path(daemon_session_path) if daemon_session_path else None,
                )
            job.findings = findings
            job.status = "completed"
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except (FeedbackAnalysisError, OSError, ValueError, TimeoutError):
            job.status = "failed"
            job.error = "Analysis could not be completed; retry or check the local configuration."
            logger.warning("Feedback analysis failed")
        except Exception:
            # Never echo transcript/search content, subprocess output or credentials.
            job.status = "failed"
            job.error = "Analysis could not be completed."
            logger.error("Unexpected feedback analysis failure")
        finally:
            job.finished_at = time.monotonic()

    async def cancel(self, job: _AnalysisJob) -> None:
        if job.task is not None and not job.task.done():
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            # A task cancelled before its coroutine starts never reaches finally.
            job.status = "cancelled"
            job.finished_at = time.monotonic()

    async def close(self) -> None:
        await asyncio.gather(*(self.cancel(job) for job in list(self.jobs.values())))
        self.jobs.clear()


def create_feedback_routes(
    projects_dir: Path | None,
    daemon_session_path: str | None,
) -> APIRouter:
    """Create a bounded read/search-only analysis API under daemon authentication."""
    root = Path(projects_dir) if projects_dir is not None else None
    jobs = _AnalysisJobs()

    @asynccontextmanager
    async def lifespan(_app: Any):
        try:
            yield
        finally:
            await jobs.close()

    router = APIRouter(prefix="/chat", tags=["chat-feedback"], lifespan=lifespan)

    @router.post("/api/feedback/analyze", response_model=AnalyzeResponse)
    async def analyze_feedback(body: AnalyzeRequest) -> AnalyzeResponse:
        if root is None:
            raise HTTPException(status_code=503, detail="Session storage not configured")
        transcript_path = _find_transcript_path(root, body.session_id)
        if transcript_path is None:
            raise HTTPException(status_code=404, detail="Session transcript not found")
        job = jobs.start(root, body.session_id, transcript_path, daemon_session_path)
        return AnalyzeResponse(analysis_id=job.analysis_id)

    @router.get("/api/feedback/analysis/{analysis_id}", response_model=AnalysisResponse)
    async def get_analysis(analysis_id: str) -> AnalysisResponse:
        return jobs.get(analysis_id).response()

    @router.delete("/api/feedback/analysis/{analysis_id}", response_model=AnalysisResponse)
    async def cancel_analysis(analysis_id: str) -> AnalysisResponse:
        job = jobs.get(analysis_id)
        await jobs.cancel(job)
        return job.response()

    return router
