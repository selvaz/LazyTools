"""Regression tests for the installed runner's configuration."""

import json
from pathlib import Path
from subprocess import CompletedProcess

import pytest
from lazybridge import Store

from lazytools.pipeline import run, waker
from lazytools.pipeline.github_adapter import GitHub
from lazytools.pipeline.writer import Stop


def test_pipeline_cli_settings_follow_flag_then_environment_precedence(monkeypatch, tmp_path):
    gate = tmp_path / "preview.sh"
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", str(gate))
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_BASH", "git-bash")
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", "original")

    land = run.arguments(["land", "17"])
    assert (land.workspace, land.gate, land.bash, land.cloud_environment) == (tmp_path, gate, "git-bash", "original")
    assert land.reviewer == "claude"

    other_workspace = tmp_path / "other"
    other_gate = tmp_path / "other.sh"
    land = run.arguments([
        "land", "17", "--workspace", str(other_workspace), "--gate", str(other_gate),
        "--bash", "custom-bash", "--cloud-environment", "override", "--reviewer", "codex",
    ])
    assert (land.workspace, land.gate, land.bash, land.cloud_environment) == (
        other_workspace, other_gate, "custom-bash", "override",
    )
    assert land.reviewer == "codex"


def test_pipeline_waker_keeps_workspace_option_and_runner_exit(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(run.__file__).resolve().parents[2]))
    db = tmp_path / "other" / ".runs" / "produce" / "pending" / "state.sqlite"
    db.parent.mkdir(parents=True)
    key = "send:pending:0"
    with Store(db=str(db)) as store:
        store.write(key, {"state": "unknown"})
    assert waker.main(["decide", "pending", "--not-sent", "--workspace", "other"]) == run.DONE
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["key"], event["choice"]) == ("decided", key, "not-sent")
    with Store(db=str(db)) as store:
        assert store.read(key)["state"] == "not-sent"


def test_pipeline_resolves_bash_and_passes_posix_gate_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run.shutil, "which", {"git-bash": "bin/bash"}.get)
    gate = tmp_path / "gate scripts" / "preview.sh"
    gate.parent.mkdir()
    gate.touch()
    calls = []

    def shell(argv, *, cwd):
        calls.append((argv, cwd))
        return CompletedProcess(argv, 2, b"")

    github = GitHub(tmp_path, gate, bash=run.resolve_bash("git-bash"), shell=shell)
    assert not github.gate_accepts(17, "a" * 40, 1)
    assert calls == [([str(tmp_path / "bin" / "bash"), gate.as_posix(), "LazyTools", "17"], tmp_path)]


def test_pipeline_rejects_windows_wsl_bash(monkeypatch, tmp_path):
    monkeypatch.setattr(run.sys, "platform", "win32")
    git_bash = tmp_path / "git-bash.exe"
    monkeypatch.setattr(run.shutil, "which", {"bash": r"c:\WINDOWS\SYSTEM32\BASH.EXE", "git-bash": str(git_bash)}.get)
    with pytest.raises(Stop, match="WSL.*--bash.*LAZYTOOLS_PIPELINE_BASH"):
        run.resolve_bash(None)
    assert run.resolve_bash("git-bash") == str(git_bash)
