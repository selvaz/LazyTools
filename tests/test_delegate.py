import json
from unittest.mock import patch

import pytest

from lazytools.code_bridge._mcp import CodeBridgeTools
from lazytools.code_bridge.cli import build_parser
from lazytools.delegate import Handle, delegate, launch
from lazytools.delegate.pipeline_handle import pipeline_status


def options(**changes):
    values = dict(
        task="inspect",
        repo="/repo",
        approach="job",
        where="local",
        profile="edit-and-run",
        mode="auto",
        pr=None,
        engine=None,
        model=None,
        effort=None,
        tier=None,
    )
    values.update(changes)
    return values


def test_read_only_forces_job_and_task_words_are_not_policy():
    with patch("lazytools.delegate.launch.launch", return_value="job-1") as start:
        handle = delegate("fix merge handling in main.py", "/repo", profile="read-only")
    assert handle == Handle("job-1", "job")
    assert start.call_args.kwargs["approach"] == "job"


def test_strict_explicit_and_auto_cloud_refused():
    with pytest.raises(ValueError, match="strict"):
        delegate("change", "/repo", where="cloud", mode="strict")
    with patch.object(launch, "_placement", return_value="cloud"), pytest.raises(ValueError, match="strict"):
        launch.launch(**options(where="auto", mode="strict"))


@pytest.mark.parametrize("profile,expected", [("read-only", "read"), ("review", "review")])
def test_local_job_profile_and_default_tier(monkeypatch, profile, expected):
    seen = {}

    class Result:
        returncode = 0
        stdout = '{"job_id":"abc"}\n'
        stderr = ""

    monkeypatch.setattr(launch.subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd) or Result())
    assert launch._job(options(profile=profile)) == "abc"
    assert seen["cmd"][seen["cmd"].index("--profile") + 1] == expected
    assert seen["cmd"][-2:] == ["--tier", "basic"]


def test_cloud_job_omits_profile_allows_cloud_and_forwards_routing(monkeypatch):
    seen = {}

    class Result:
        returncode = 0
        stdout = '{"job_id":"abc"}\n'
        stderr = ""

    monkeypatch.setattr(launch.subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd) or Result())
    launch._job(options(where="cloud", engine="codex", model="m", effort="high", tier="critical"))
    assert "--profile" not in seen["cmd"]
    for flag in ("--allow-cloud", "--model", "--effort", "--tier"):
        assert flag in seen["cmd"]


def test_pipeline_launch_uses_detach_and_records_all_options(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(launch, "_spawn_detached", lambda argv, log, **kw: seen.update(argv=argv, kw=kw))
    run = launch._pipeline(options(approach="pipeline", engine="claude", model="m", effort="high", tier="critical"))
    spec = json.loads((tmp_path / ".runs" / "delegate" / run / "launch.json").read_text())
    assert (spec["engine"], spec["model"], spec["effort"], spec["tier"]) == ("claude", "m", "high", "critical")
    assert seen["argv"][2:4] == [
        "lazytools.delegate.pipeline_worker",
        str(tmp_path / ".runs" / "delegate" / run / "launch.json"),
    ]


@pytest.mark.parametrize("status", ["produced", "merged", "ready", "needs-decision", "waiting", "failed"])
def test_pipeline_handle_reports_driver_states(tmp_path, monkeypatch, status):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    path = tmp_path / ".runs" / "delegate" / "run" / "status.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"status": status}))
    assert pipeline_status("run")["status"] == status
    if status != "waiting":
        assert Handle("run", "pipeline").result()["status"] == status


def test_wait_is_bounded():
    with patch.object(Handle, "status", return_value={"status": "running"}):
        assert Handle("missing", "job").wait(0)["timed_out"] is True


def test_mcp_exposes_delegate_tools():
    names = {tool.name for tool in CodeBridgeTools(root="/").as_tools()}
    assert {"delegate", "delegate_status", "delegate_wait"} <= names


def test_cli_delegate_queries_require_handle_kind():
    parser = build_parser()
    args = parser.parse_args(["delegate-status", "delegate-123", "--kind", "pipeline"])
    assert (args.delegate_id, args.kind) == ("delegate-123", "pipeline")
    with pytest.raises(SystemExit):
        parser.parse_args(["delegate-status", "delegate-123"])
