"""Exercise the chat entry point without starting a server or opening a browser."""

from unittest.mock import Mock

import pytest

pytest.importorskip("click")
pytest.importorskip("uvicorn")
config = pytest.importorskip("amplifierd.config")

from click.testing import CliRunner

from chat_plugin.cli import main


@pytest.fixture
def cli_runtime(tmp_path, monkeypatch):
    import logging
    import os
    import threading
    import webbrowser

    import uvicorn
    from amplifierd import daemon_session

    for name in tuple(os.environ):
        if name.startswith("AMPLIFIERD_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AMPLIFIERD_DAEMON_SESSION_PATH", "unchanged")

    # Keep the real settings class: it refers to its own class-level settings
    # source state while constructing. Only redirect the user settings directory.
    monkeypatch.setattr(config, "_DEFAULT_HOME_DIR", tmp_path)
    effects = {}
    for module, name in (
        (logging, "basicConfig"),
        (daemon_session, "create_session_dir"),
        (daemon_session, "setup_session_log"),
        (threading, "Thread"),
        (webbrowser, "open"),
        (uvicorn, "run"),
    ):
        effect = Mock(return_value=tmp_path / "run")
        monkeypatch.setattr(module, name, effect)
        effects[name] = effect
    return effects


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.20", "chat.example"])
def test_network_bind_rejected_before_side_effects(host, cli_runtime):
    import os

    result = CliRunner().invoke(main, ["--host", host])

    assert result.exit_code == 2
    assert "Refusing to listen" in result.output
    assert "AMPLIFIERD_API_KEY" in result.output
    assert "--api-key" not in result.output
    assert os.environ["AMPLIFIERD_DAEMON_SESSION_PATH"] == "unchanged"
    assert "AMPLIFIERD_HOST" not in os.environ
    for effect in cli_runtime.values():
        effect.assert_not_called()


def test_environment_bind_is_checked(cli_runtime, monkeypatch):
    monkeypatch.setenv("AMPLIFIERD_HOST", "0.0.0.0")

    result = CliRunner().invoke(main, [])

    assert result.exit_code == 2
    for effect in cli_runtime.values():
        effect.assert_not_called()


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_bind_keeps_startup_behavior(host, cli_runtime):
    result = CliRunner().invoke(main, ["--host", host, "--no-browser"])

    assert result.exit_code == 0, result.output
    cli_runtime["create_session_dir"].assert_called_once()
    cli_runtime["setup_session_log"].assert_called_once()
    cli_runtime["run"].assert_called_once_with(
        "amplifierd.app:create_app",
        host=host,
        port=8410,
        reload=False,
        log_level="info",
        factory=True,
    )
    cli_runtime["Thread"].assert_not_called()


@pytest.mark.parametrize(
    "setting", ["AMPLIFIERD_API_KEY", "AMPLIFIERD_ALLOW_UNAUTHENTICATED_NETWORK"]
)
def test_explicit_network_configuration_is_honored(setting, cli_runtime, monkeypatch):
    monkeypatch.setenv(setting, "test-only-key" if setting.endswith("API_KEY") else "true")

    result = CliRunner().invoke(main, ["--host", "0.0.0.0", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert cli_runtime["run"].call_args.kwargs["host"] == "0.0.0.0"


def test_cli_host_overrides_network_host_in_settings(cli_runtime, monkeypatch):
    monkeypatch.setenv("AMPLIFIERD_HOST", "0.0.0.0")

    result = CliRunner().invoke(main, ["--host", "127.0.0.1", "--no-browser"])

    assert result.exit_code == 0, result.output
    assert cli_runtime["run"].call_args.kwargs["host"] == "127.0.0.1"


@pytest.mark.parametrize("reload", [False, True])
def test_cli_hostname_reaches_real_factory_host_validation(cli_runtime, monkeypatch, reload):
    import asyncio
    import importlib

    import httpx
    from amplifierd.security import hosts, origins
    from chat_plugin import create_router

    monkeypatch.setenv("AMPLIFIERD_API_KEY", "synthetic-cli-key")
    monkeypatch.setenv("CHAT_PLUGIN_HOME_DIR", str(config._DEFAULT_HOME_DIR / "chat"))
    monkeypatch.setattr(hosts, "get_dns_name", lambda: None)
    monkeypatch.setattr(origins, "get_dns_name", lambda: None)
    observed = {}

    def run_factory(app_path, **kwargs):
        module, name = app_path.split(":")
        app = getattr(importlib.import_module(module), name)()
        observed["host"] = app.state.settings.host
        app.state.session_manager = None
        app.state.event_bus = None
        app.state.bundle_registry = None
        app.include_router(create_router(app.state))

        async def request():
            transport = httpx.ASGITransport(app=app, client=("198.51.100.20", 12345))
            async with httpx.AsyncClient(
                transport=transport, base_url="http://chat.example"
            ) as client:
                return await client.get(
                    "/chat/health", headers={"authorization": "Bearer synthetic-cli-key"}
                )

        observed["status"] = asyncio.run(request()).status_code
        assert kwargs["reload"] is reload

    cli_runtime["run"].side_effect = run_factory
    args = ["--host", "chat.example", "--no-browser"]
    if reload:
        args.append("--reload")
    result = CliRunner().invoke(main, args)

    assert result.exit_code == 0, repr(result.exception)
    assert observed == {"host": "chat.example", "status": 200}
