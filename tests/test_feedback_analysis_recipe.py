"""The feedback recipe passes data to a fixed deterministic program, not an agent."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RECIPE_PATH = ROOT / "recipes" / "feedback-analysis.yaml"


@pytest.fixture
def recipe():
    return yaml.safe_load(RECIPE_PATH.read_text())


def test_recipe_contract(recipe):
    assert recipe["name"] == "feedback-analysis"
    assert recipe["version"] == "1.1.0"
    assert set(recipe["tags"]) == {"feedback", "analysis", "session"}
    assert recipe["context"] == {
        "projects_dir": "", "session_id": "", "transcript_path": "", "daemon_session_path": "",
    }
    assert len(recipe["steps"]) == 1
    step = recipe["steps"][0]
    assert step == {
        "id": "feedback-analysis",
        "type": "bash",
        "command": "python -m chat_plugin.feedback_analysis",
        "env": {
            "PROJECTS_DIR": "{{projects_dir}}", "SESSION_ID": "{{session_id}}",
            "TRANSCRIPT_PATH": "{{transcript_path}}", "DAEMON_SESSION_PATH": "{{daemon_session_path}}",
        },
        "timeout": 120, "on_error": "fail", "parse_json": True, "output": "all_findings",
    }
    assert "{{" not in step["command"]
    assert "agent" not in step and "prompt" not in step


def run_helper(recipe, context):
    step = recipe["steps"][0]
    env = os.environ.copy()
    env.update({name: context[value[2:-2]] for name, value in step["env"].items()})
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "chat_plugin.feedback_analysis"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=10,
    )


def test_recipe_environment_preserves_hostile_path_as_data(recipe, tmp_path):
    marker = tmp_path / "NOT_CREATED"
    root = tmp_path / "projects'$(touch NOT_CREATED)"
    path = root / "project" / "sessions" / "sess-123" / "transcript.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"role": "user", "content": "ordinary text"}) + "\n")
    result = run_helper(recipe, {
        "projects_dir": str(root), "session_id": "sess-123",
        "transcript_path": str(path), "daemon_session_path": "",
    })
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []
    assert not marker.exists() and not (ROOT / marker.name).exists()


def test_recipe_missing_required_context_fails_not_empty_success(recipe):
    result = run_helper(recipe, recipe["context"])
    assert result.returncode != 0
    assert result.stdout.strip() != "[]"
    assert result.stderr
