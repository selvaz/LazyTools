from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from lazytools.code_bridge import _coder_actions
from test_code_bridge_coder_cards import request
from test_code_bridge_continuations import git


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, _coder_actions.Workspace]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init")
    git(repo, "config", "user.name", "Bridge Trial")
    git(repo, "config", "user.email", "bridge@example.invalid")
    (repo / "tracked.txt").write_text("tracked", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-m", "fixture")
    for name in (".test-run", "pip"):
        (repo / name).mkdir()
        (repo / name / "cache").write_text("cache", encoding="utf-8")
    return repo, _coder_actions.Workspace.capture(repo, None, autonomy=True)


def test_real_checkout_local_commands(checkout):
    repo, workspace = checkout
    commands = [
        "git rm -r --cached -- .test-run",
        f"Remove-Item {repo / '.test-run'} -Recurse",
        f"Remove-Item {repo / 'pip'} -Recurse",
        f"Remove-Item -LiteralPath {repo / 'pip'} -Recurse",
        "git restore --source=HEAD --staged --worktree tracked.txt",
        "git checkout -- tracked.txt",
    ]
    for command in commands:
        assert workspace.classify(request(repo, command, provider="codex")) == "checkout_local", command


@pytest.mark.parametrize("command", [
    "git log -4 --format=%h",
    'git log -4 --format="%h %s"',
    "git show --pretty=format:%h",
    "git log --date=format:%Y-%m-%d",
    "git log --date format:%Y-%m-%d",
    "git diff --format=%h --check",
    "powershell -Command git log -4 --format=%h",
])
def test_git_read_only_format_options(checkout, command):
    repo, workspace = checkout
    req = request(repo, command, provider="codex")
    assert workspace.classify(req) == "checks_in_checkout"
    assert workspace.action(req, ticket_kind="checks_in_checkout") is not None


@pytest.mark.parametrize("command", [
    'Remove-Item "%VAR%"',
    'git log --grep="%AUTHOR%"',
    "git log -- --format=%h",
    "git diff --output=patch.txt --format=%h",
    "git status %h",
    'git rev-parse "%REF%"',
    "git commit --format=%h",
    'cmd.exe /c "git log --format=%FMT%"',
    'git log --format=%h "%REF%"',
    'git log --format="%h & %s"',
])
def test_percent_remains_shell_meta_outside_read_only_git_format_values(checkout, command):
    repo, workspace = checkout
    req = request(repo, command, provider="codex")
    assert workspace.classify(req) == "unknown"
    assert workspace.action(req, ticket_kind="checks_in_checkout") is None


def test_real_read_only_powershell_compound(checkout):
    repo, workspace = checkout
    command = (
        "powershell -Command \"git status -sb; git log -4 --format=oneline; "
        "git diff main --check; git diff --stat main\""
    )
    assert workspace.classify(request(repo, command, provider="codex")) == "checks_in_checkout"


@pytest.mark.parametrize("command", [
    "rm -rf -- ../outside", "Remove-Item /outside -Recurse", "Remove-Item .git -Recurse",
    "git restore -- ../outside", "git checkout -- .git/config",
])
def test_checkout_local_rejects_escape_attempts(checkout, command):
    repo, workspace = checkout
    assert workspace.classify(request(repo, command, provider="codex")) != "checkout_local"


def test_checkout_local_rejects_link_escape_and_tracked_delete(checkout, tmp_path):
    repo, workspace = checkout
    outside = tmp_path / "outside"
    outside.mkdir()
    link = repo / "junction"
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)
    assert workspace.classify(request(repo, "Remove-Item junction -Recurse", provider="codex")) != "checkout_local"
    assert workspace.classify(request(repo, "rm -- tracked.txt")) == "delete_files"


@pytest.mark.parametrize("command", [
    "Remove-Item TRACKED.TXT",
    'Remove-Item "{repo}/SUB" -Recurse',
    "rm -rf SUB",
    "rm -rf TRACKED.TXT",
])
def test_case_variant_tracked_deletion(checkout, command):
    repo, workspace = checkout
    if not (repo / "TRACKED.TXT").is_file():
        pytest.skip("requires a case-insensitive filesystem")
    (repo / "sub").mkdir()
    (repo / "sub" / "tracked.txt").touch()
    git(repo, "add", "sub/tracked.txt")
    assert workspace.classify(request(repo, command.format(repo=repo.as_posix()), provider="codex")) == "delete_files"


@pytest.mark.parametrize("command", [
    "git restore .", "git restore sub", "git checkout -- .", "git checkout -- sub",
])
def test_checkout_local_rejects_directory_operands_with_links(checkout, tmp_path, command):
    repo, workspace = checkout
    link = repo / "sub" / "linked"
    link.mkdir(parents=True)
    tracked = link / "tracked.txt"
    tracked.write_text("tracked", encoding="utf-8")
    git(repo, "add", "sub/linked/tracked.txt")
    tracked.unlink()
    link.rmdir()

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "tracked.txt").write_text("outside", encoding="utf-8")
    if os.name == "nt":
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(link), str(outside)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)

    assert workspace.classify(request(repo, command, provider="codex")) == "unknown"


@pytest.mark.parametrize("command", [
    "git restore .", "git checkout -- .",
])
def test_checkout_local_rejects_directory_operands_with_protected_files(checkout, command):
    repo, workspace = checkout
    settings = repo / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{}", encoding="utf-8")
    git(repo, "add", "-f", ".claude/settings.json")
    settings.write_text('{"fixture": true}', encoding="utf-8")
    assert workspace.classify(request(repo, command, provider="codex")) == "unknown"


@pytest.mark.parametrize("command", [
    'git restore -- "*.txt"', 'git checkout -- ":(literal)tracked.txt"',
    "git restore --pathspec-from-file=tracked.txt", "git restore -- . tracked.txt",
])
def test_checkout_local_rejects_nonliteral_restore_operands(checkout, command):
    repo, workspace = checkout
    assert workspace.classify(request(repo, command, provider="codex")) == "unknown"


@pytest.mark.parametrize("command", [
    "git restore sub", "git checkout -- sub", "git restore --staged sub",
    "git restore --source=HEAD sub",
])
def test_checkout_local_rejects_directories_in_git_even_when_worktree_has_a_file(checkout, command):
    repo, workspace = checkout
    directory = repo / "sub"
    directory.mkdir()
    (directory / "tracked.txt").touch()
    git(repo, "add", "sub/tracked.txt")
    git(repo, "commit", "-m", "Track directory contents")
    (directory / "tracked.txt").unlink()
    directory.rmdir()
    directory.touch()
    if "--source" in command or "--staged" in command:
        git(repo, "add", "sub", "sub/tracked.txt")
    assert workspace.classify(request(repo, command, provider="codex")) == "unknown"
