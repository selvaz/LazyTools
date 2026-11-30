"""Regression coverage for routine commands requested by coding workers."""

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
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0'\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "tests").mkdir()
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "fixture"], cwd=repo, check=True, capture_output=True)
    return _coder_actions.Workspace.capture(repo, None, autonomy=True)


def classify(workspace: _coder_actions.Workspace, command: str) -> str:
    """Use the same Workspace classifier called by the registry job gate."""
    return workspace.classify(request(workspace.cwd, command))


@pytest.mark.parametrize(
    "command",
    [
        "{python} --version",
        "{python} -m unittest discover -s tests -t .",
        "{python} -m compileall -q pkg tests",
    ],
)
def test_repo_venv_python_checks_are_delegated(workspace: _coder_actions.Workspace, command: str) -> None:
    venv = workspace.cwd / ".venv"
    (venv / "Scripts").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = fixture\n", encoding="utf-8")
    python = venv / "Scripts" / "python.exe"
    python.write_text("", encoding="utf-8")

    # Claude runs these commands through Bash, including on Windows.  Keep the
    # path quoted and use shell-portable separators so backslashes are not
    # consumed as Bash escapes.
    interpreter = f'"{python.as_posix()}"'
    approval = request(workspace.cwd, command.format(python=interpreter))
    assert workspace.classify(approval) == "checks_in_checkout"
    scoped = workspace.action(approval, ticket_kind="checks_in_checkout")
    assert scoped is not None
    assert scoped[1].argv[0] == "python"


def test_read_only_curl_get_is_delegated(workspace: _coder_actions.Workspace) -> None:
    command = "curl -s -m 30 -A ua -i https://pvp.giustizia.it/robots.txt | head -4"
    segments = _coder_actions.compound_requests(request(workspace.cwd, command), workspace.cwd)

    assert segments is not None
    assert [workspace.classify(segment) for segment in segments] == ["network_other", "checks_in_checkout"]


def test_read_only_python_https_get_is_delegated(workspace: _coder_actions.Workspace) -> None:
    command = (
        'python -c "import urllib.request; '
        "print(urllib.request.urlopen('https://example.com/robots.txt').read().decode())\""
    )

    assert classify(workspace, command) == "network_other"


def test_plain_git_commit_is_delegated(workspace: _coder_actions.Workspace) -> None:
    assert classify(workspace, 'git commit -m "Record routine command support"') == "git_local"


def test_read_only_compound_is_delegated(workspace: _coder_actions.Workspace) -> None:
    command = (
        "cat README.md pyproject.toml .gitignore; "
        "python -c \"from pathlib import Path; print(Path('README.md').read_text())\""
    )
    segments = _coder_actions.compound_requests(request(workspace.cwd, command), workspace.cwd)

    assert segments is not None
    assert [workspace.classify(segment) for segment in segments] == ["checks_in_checkout", "checks_in_checkout"]


@pytest.mark.parametrize(
    ("command", "dangerous_class"),
    [
        ("git push origin main", "push_default_branch"),
        ("rm -rf ../operator-data", "delete_files"),
        ("curl -d payload https://example.com/submit", "payment_or_external_post"),
        ("curl -H Authorization:secret https://example.com/private", "payment_or_external_post"),
        ('python -c "print(open(\'.netrc\').read())"', "checks_in_checkout"),
    ],
)
def test_dangerous_forms_do_not_receive_a_delegated_action(
    workspace: _coder_actions.Workspace, command: str, dangerous_class: str,
) -> None:
    approval = request(workspace.cwd, command)
    kind = workspace.classify(approval)

    assert kind == dangerous_class
    assert workspace.action(approval, ticket_kind=kind) is None


def test_curl_cannot_write_outside_checkout(workspace: _coder_actions.Workspace) -> None:
    approval = request(workspace.cwd, "curl -o ../response https://example.com/data")
    kind = workspace.classify(approval)

    assert kind == "network_other"
    assert workspace.action(approval, ticket_kind=kind) is None
