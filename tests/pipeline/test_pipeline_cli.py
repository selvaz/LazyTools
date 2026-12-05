"""Regression tests for the installed runner's configuration."""

import json
from pathlib import Path

from lazybridge import Store

from lazytools.pipeline import run, waker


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
