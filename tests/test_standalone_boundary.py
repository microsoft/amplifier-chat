"""Offline integration checks against the real standalone daemon app factory.

Install the standalone and test extras to run these checks. The daemon lifespan
is never entered: no bundle prewarm, daemon listener, or provider calls run.
"""

from pathlib import Path

import httpx
import pytest

pytest.importorskip("amplifierd.app")

from amplifierd.app import create_app
from amplifierd.config import DaemonSettings
from amplifierd.security import hosts, origins

from chat_plugin import create_router


@pytest.fixture
def standalone_app(tmp_path, monkeypatch):
    import os

    for name in tuple(os.environ):
        if name.startswith("AMPLIFIERD_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CHAT_PLUGIN_HOME_DIR", str(tmp_path / "chat"))
    monkeypatch.setattr(hosts, "get_dns_name", lambda: None)
    monkeypatch.setattr(origins, "get_dns_name", lambda: None)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    settings = DaemonSettings(
        _settings_dir=tmp_path,
        home_dir=tmp_path / "daemon",
        projects_dir=tmp_path / "projects",
        host="0.0.0.0",
        api_key="test-only-boundary-key",
        default_bundle=None,
        bundles={},
    )
    app = create_app(settings)
    app.state.session_manager = None
    app.state.event_bus = None
    app.state.bundle_registry = None
    app.include_router(create_router(app.state))
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("client_ip", "headers", "status"),
    [
        ("127.0.0.1", {}, 200),
        ("198.51.100.20", {}, 401),
        ("198.51.100.20", {"authorization": "Bearer incorrect-test-key"}, 401),
        ("198.51.100.20", {"authorization": "Bearer test-only-boundary-key"}, 200),
        ("198.51.100.20", {"x-forwarded-for": "127.0.0.1"}, 401),
        ("127.0.0.1", {"x-forwarded-for": "198.51.100.20"}, 401),
    ],
)
async def test_chat_api_key_boundary(standalone_app, client_ip, headers, status):
    transport = httpx.ASGITransport(app=standalone_app, client=(client_ip, 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        response = await client.get("/chat/health", headers=headers)
    assert response.status_code == status
    if status == 200:
        assert response.json() == {"status": "ok", "plugin": "chat"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "authorized_status"),
    [
        ("POST", "/chat/api/feedback/analyze", 404),
        ("GET", "/chat/api/feedback/analysis/missing", 404),
        ("DELETE", "/chat/api/feedback/analysis/missing", 404),
    ],
)
async def test_feedback_jobs_keep_daemon_authentication(
    standalone_app, method, path, authorized_status
):
    transport = httpx.ASGITransport(
        app=standalone_app, client=("198.51.100.20", 12345)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        data = {"json": {"session_id": "missing"}} if method == "POST" else {}
        for headers in ({}, {"authorization": "Bearer incorrect-test-key"}):
            assert (await client.request(method, path, headers=headers, **data)).status_code == 401
        response = await client.request(
            method, path,
            headers={"authorization": "Bearer test-only-boundary-key"},
            **data,
        )
    # Correct credentials reach the scoped API rather than a new unauthenticated bypass.
    assert response.status_code == authorized_status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"host": "unlisted.example"}, 403),
        ({"origin": "https://unlisted.example"}, 403),
        ({"origin": "null"}, 403),
        ({"origin": "http://localhost"}, 200),
    ],
)
async def test_host_and_origin_checked_before_local_auth_bypass(standalone_app, headers, status):
    transport = httpx.ASGITransport(app=standalone_app, client=("127.0.0.1", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        response = await client.get("/chat/health", headers=headers)
    assert response.status_code == status


@pytest.mark.asyncio
async def test_host_check_runs_before_api_key_check(standalone_app):
    transport = httpx.ASGITransport(app=standalone_app, client=("198.51.100.20", 12345))
    async with httpx.AsyncClient(transport=transport, base_url="http://unlisted.example") as client:
        response = await client.get("/chat/health")
    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        [(b"host", b"unlisted.example")],
        [(b"host", b"localhost"), (b"origin", b"https://unlisted.example")],
    ],
)
async def test_websocket_host_and_origin_validation(standalone_app, headers):
    messages = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        messages.append(message)

    await standalone_app(
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": "/chat/health",
            "raw_path": b"/chat/health",
            "query_string": b"",
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8410),
        },
        receive,
        send,
    )
    assert messages == [{"type": "websocket.close", "code": 1008}]
