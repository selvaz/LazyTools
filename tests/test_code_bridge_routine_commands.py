"""Regression coverage for the deliberately small routine-command gate."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lazytools.code_bridge import _coder_actions
from test_code_bridge_coder_cards import request


@pytest.fixture
def workspace(tmp_path: Path) -> _coder_actions.Workspace:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "feature/work"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Routine Test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "routine@example.invalid"], cwd=repo, check=True)
    (repo / "pkg").mkdir()
    (repo / "tests").mkdir()
    (repo / "pkg" / "module.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "fixture"], cwd=repo, check=True, capture_output=True)
    return _coder_actions.Workspace.capture(repo, None, autonomy=True)


def delegated(workspace: _coder_actions.Workspace, command: str) -> bool:
    approval = request(workspace.cwd, command)
    return workspace.action(approval, ticket_kind=workspace.classify(approval)) is not None


def venv_python(workspace: _coder_actions.Workspace) -> str:
    venv = workspace.cwd / ".venv"
    (venv / "Scripts").mkdir(parents=True, exist_ok=True)
    (venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
    python = venv / "Scripts" / "python.exe"
    python.write_text("", encoding="utf-8")
    return f'"{python.as_posix()}"'


def test_job_interpreter_version_is_delegated(workspace: _coder_actions.Workspace) -> None:
    assert delegated(workspace, f"{venv_python(workspace)} --version")


@pytest.mark.parametrize("module", ["pytest", "unittest", "compileall"])
def test_job_interpreter_module_with_checkout_path_is_delegated(
    workspace: _coder_actions.Workspace, module: str,
) -> None:
    path = "tests" if module != "compileall" else "pkg"
    assert delegated(workspace, f"{venv_python(workspace)} -m {module} {path}")


def test_plain_git_commit_message_is_delegated(workspace: _coder_actions.Workspace) -> None:
    assert delegated(workspace, 'git commit -m "Record checked change"')


@pytest.mark.parametrize("command", [
    "python -c \"print('not delegated')\"",
    "curl -q https://example.com/",
    "python -m pytest ../outside",
    "python -m unittest ../outside",
    "python -m compileall ../outside",
    'git commit -F message.txt',
    'git commit --message="not the exact form"',
])
def test_other_widened_forms_do_not_receive_delegated_actions(
    workspace: _coder_actions.Workspace, command: str,
) -> None:
    assert not delegated(workspace, command)


def test_compileall_rejects_external_pycache_link(workspace: _coder_actions.Workspace, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (workspace.cwd / "pkg" / "__pycache__").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")

    assert not delegated(workspace, "python -m compileall pkg")
