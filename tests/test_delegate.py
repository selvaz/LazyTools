import json
import subprocess
from unittest.mock import patch

import pytest

from lazytools.code_bridge._launch import resolve_launch
from lazytools.code_bridge._mcp import CodeBridgeTools
from lazytools.code_bridge.cli import build_parser
from lazytools.delegate import Handle, delegate, launch
from lazytools.delegate.pipeline_handle import pipeline_status
from lazytools.pipeline.reviewers import Reviewer
from lazytools.pipeline.run import _binding_matches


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


@pytest.mark.parametrize("profile", ["read-only", "review"])
def test_local_job_profile_and_default_tier(monkeypatch, tmp_path, profile):
    seen = {}

    class Result:
        returncode = 0
        stdout = '{"job_id":"abc"}\n'
        stderr = ""

    monkeypatch.setattr(launch.subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, **kw) or Result())
    assert launch._job(options(repo=str(tmp_path), profile=profile, engine="codex")) == "abc"
    assert seen["cmd"][seen["cmd"].index("--profile") + 1] == "review"
    assert seen["stdin"] is subprocess.DEVNULL
    assert "env" in seen
    parsed = build_parser().parse_args(seen["cmd"][3:])
    resolved = resolve_launch(parsed.engine, tmp_path, parsed.profile, parsed.network, parsed.launch_mode)
    assert resolved.policy.profile == "read" and resolved.policy.tool_classes == frozenset({"read"})


def test_cloud_job_omits_profile_allows_cloud_and_forwards_routing(monkeypatch):
    seen = {}

    class Result:
        returncode = 0
        stdout = '{"job_id":"abc"}\n'
        stderr = ""

    monkeypatch.setattr(launch.subprocess, "run", lambda cmd, **kw: seen.update(cmd=cmd, **kw) or Result())
    launch._job(options(where="cloud", engine="codex"))
    assert "--profile" not in seen["cmd"]
    assert "--allow-cloud" in seen["cmd"]
    parsed = build_parser().parse_args(seen["cmd"][3:])
    assert (parsed.where, parsed.engine, parsed.allow_cloud) == ("cloud", "codex", True)


@pytest.mark.parametrize("key", ["model", "effort", "tier"])
def test_cloud_job_refuses_unhonoured_routing(key):
    with pytest.raises(ValueError, match="cannot honour"):
        launch._job(options(where="cloud", engine="codex", **{key: "choice"}))


def test_read_profiles_force_auto_local_and_refuse_explicit_cloud():
    assert launch._placement(options(where="auto", profile="read-only")) == "local"
    with pytest.raises(ValueError, match="cannot be used with cloud"):
        launch._placement(options(where="cloud", profile="review"))


def test_pipeline_launch_uses_detach_and_records_all_options(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(launch, "_require_lazytools_origin", lambda repo: None)
    monkeypatch.setattr(launch, "_spawn_detached", lambda argv, log, **kw: seen.update(argv=argv, kw=kw))
    run = launch._pipeline(options(approach="pipeline", engine="claude"))
    spec = json.loads((tmp_path / ".runs" / "delegate" / run / "launch.json").read_text())
    assert (spec["engine"], spec["model"], spec["effort"], spec["tier"]) == ("claude", None, None, None)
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


def test_pipeline_handle_does_not_stop_at_produced_when_land_follows(tmp_path, monkeypatch):
    from lazybridge import Store

    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    produce = tmp_path / ".runs" / "produce" / "run" / "state.sqlite"
    produce.parent.mkdir(parents=True)
    with Store(db=str(produce)) as store:
        store.write("outcome", {"status": "produced", "pr": 17})
    land = tmp_path / ".runs" / "land" / "17" / "state.sqlite"
    land.parent.mkdir(parents=True)
    with Store(db=str(land)) as store:
        store.write("outcome", {"status": "blocked", "reason": "gate"})
    assert pipeline_status("run")["status"] == "blocked"


def test_stopped_pipeline_driver_is_terminal(tmp_path, monkeypatch):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    sidecar = tmp_path / ".runs" / "delegate" / "run" / "status.json"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(json.dumps({"status": "stopped", "driver_status": "waiting"}))
    assert Handle("run", "pipeline").wait()["status"] == "stopped"


def test_pipeline_origin_is_confined(monkeypatch, tmp_path):
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, "x/other.git\n", ""))
    with pytest.raises(ValueError, match="selvaz/LazyTools"):
        launch._require_lazytools_origin(tmp_path)


@pytest.mark.parametrize("where", ["local", "cloud"])
@pytest.mark.parametrize("key", ["model", "effort"])
def test_pipeline_refuses_model_and_effort(monkeypatch, where, key):
    monkeypatch.setattr(launch, "_require_lazytools_origin", lambda repo: None)
    with pytest.raises(ValueError, match=f"does not accept {key}"):
        launch._pipeline(options(approach="pipeline", where=where, engine="codex", **{key: "x"}))


def test_worker_never_forwards_model_or_effort():
    import inspect

    from lazytools.delegate import pipeline_worker

    source = inspect.getsource(pipeline_worker)
    assert '"model"' not in source and '"effort"' not in source


@pytest.mark.parametrize(
    "binding, expected",
    [
        ({"title": "t"}, "codex"),  # cloud produce binding: no writer, no engine
        ({"writer": "local", "engine": "claude"}, "claude"),
        ({"writer": "local"}, None),
    ],
)
def test_producing_engine_reads_cloud_and_local_bindings(tmp_path, monkeypatch, binding, expected):
    from lazybridge import Store

    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    state = tmp_path / ".runs" / "produce" / "run" / "state.sqlite"
    state.parent.mkdir(parents=True)
    with Store(db=str(state)) as store:
        store.write("outcome", {"status": "produced", "pr": 17})
        store.write("binding", binding)
    assert launch._producing_engine(17) == expected


@pytest.mark.parametrize(
    "url, ok",
    [
        ("https://github.com/selvaz/LazyTools", True),
        ("https://github.com/selvaz/LazyTools.git", True),
        ("git@github.com:selvaz/LazyTools.git", True),
        ("ssh://git@github.com/selvaz/LazyTools.git", True),
        ("https://evilgithub.com/selvaz/LazyTools", False),
        ("https://github.com/evil/selvaz/LazyTools", False),
        ("https://github.com/selvaz/LazyTools-fork.git", False),
        ("https://example.com/x/github.com/selvaz/LazyTools", False),
    ],
)
def test_pipeline_origin_matches_exactly(monkeypatch, tmp_path, url, ok):
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, url + "\n", ""))
    if ok:
        launch._require_lazytools_origin(tmp_path)
    else:
        with pytest.raises(ValueError, match="selvaz/LazyTools"):
            launch._require_lazytools_origin(tmp_path)


def test_old_pipeline_binding_can_resume_without_new_routing_keys():
    old = {"title": "t", "brief_sha256": "hash", "revision": 1}
    assert _binding_matches(old, {**old, "writer": "cloud", "engine": "codex"})


def test_pipeline_reviewer_receives_model_and_effort(tmp_path):
    reviewer = Reviewer("codex", tmp_path, object(), lambda: 0, model="chosen", effort="high")
    assert reviewer.routing == {"model": "chosen", "effort": "high"}


def test_mcp_delegate_refuses_scoped_parent(monkeypatch, tmp_path):
    monkeypatch.setattr("lazytools.code_bridge._mcp.record_operation", lambda *args, **kwargs: object())
    with pytest.raises(Exception, match="code_bridge_submit"):
        CodeBridgeTools(root=str(tmp_path)).delegate("task", str(tmp_path), approach="job", where="local")


@pytest.mark.parametrize("method", ["delegate_status", "delegate_wait"])
def test_mcp_delegate_job_queries_apply_root_confinement(monkeypatch, tmp_path, method):
    root = tmp_path / "code"
    root.mkdir()
    job = {"job_id": "other-job", "cwd": str(tmp_path / "other")}
    monkeypatch.setattr("lazytools.code_bridge._store.default_db_path", lambda: tmp_path / "jobs.sqlite")
    (tmp_path / "jobs.sqlite").touch()
    monkeypatch.setattr("lazytools.code_bridge._store.build_store", lambda path: object())
    monkeypatch.setattr("lazytools.code_bridge._store.build_job_registry", lambda store: object())
    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda *args: job)
    monkeypatch.setattr("lazytools.code_bridge._mcp.authorize", lambda operation: None)
    with pytest.raises(Exception, match="outside the code root"):
        getattr(CodeBridgeTools(str(root)), method)("other-job", "job", *(() if method == "delegate_status" else (0,)))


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
