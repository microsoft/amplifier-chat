"""Installed-wheel checks; opt in with CHAT_REQUIRE_INSTALLED=1.

Run after installing the non-editable standalone and test extras. These checks
use normal imports, not direct source-file loading, and verify installed bytes.
"""

import base64
import hashlib
import importlib
import importlib.metadata
import os
from pathlib import Path
import sysconfig

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("CHAT_REQUIRE_INSTALLED") != "1",
    reason="requires a non-editable standalone wheel installation",
)

ROOT = Path(__file__).resolve().parent.parent
DAEMON_REVISION = "8571e6ae2da672c555614fcef0c62f8546eb3111"


def test_installed_chat_metadata_pins_both_daemon_extras():
    requirements = importlib.metadata.requires("amplifier-chat") or []
    for extra in ("standalone", "dev"):
        assert any(
            f"git+https://github.com/microsoft/amplifierd@{DAEMON_REVISION}" in value
            and f"extra == '{extra}'" in value.replace('"', "'")
            for value in requirements
        )


def test_normal_import_uses_installed_chat_cli_bytes():
    site_packages = Path(sysconfig.get_path("purelib")).resolve()
    source = ROOT / "src" / "chat_plugin" / "cli.py"
    module = importlib.import_module("chat_plugin.cli")
    installed = Path(module.__file__).resolve()
    assert installed == site_packages / "chat_plugin" / "cli.py"
    assert hashlib.sha256(installed.read_bytes()).digest() == hashlib.sha256(
        source.read_bytes()
    ).digest()


def test_chat_and_daemon_have_disjoint_distribution_paths():
    chat = importlib.metadata.distribution("amplifier-chat")
    daemon = importlib.metadata.distribution("amplifierd")
    # Compare every resolved RECORD path, not only module filenames.
    chat_paths = {Path(chat.locate_file(item)).resolve() for item in chat.files or []}
    daemon_paths = {Path(daemon.locate_file(item)).resolve() for item in daemon.files or []}
    assert not chat_paths.intersection(daemon_paths)
    assert not any(str(item).startswith("amplifierd/") for item in chat.files or [])


def test_all_daemon_modules_match_their_single_owner_wheel_record():
    daemon = importlib.metadata.distribution("amplifierd")
    records = {str(item): item for item in daemon.files or []}
    for name in (
        "amplifierd.app",
        "amplifierd.config",
        "amplifierd.security.hosts",
        "amplifierd.security.middleware",
        "amplifierd.persistence",
        "amplifierd.spawn",
        "amplifierd.threading",
        "amplifierd.routes.agents",
        "amplifierd.routes.sessions",
        "amplifierd.state.session_handle",
        "amplifierd.state.session_manager",
    ):
        relative = name.replace(".", "/") + ".py"
        record = records[relative]
        assert record.hash is not None and record.hash.mode == "sha256"
        module = importlib.import_module(name)
        installed = Path(module.__file__).resolve()
        assert installed == Path(daemon.locate_file(record)).resolve()
        digest = base64.urlsafe_b64encode(hashlib.sha256(installed.read_bytes()).digest())
        assert digest.rstrip(b"=").decode() == record.hash.value, name
