import json
import subprocess
from unittest.mock import patch

import pytest

from lazytools.code_bridge._launch import resolve_launch
from lazytools.code_bridge._mcp import CodeBridgeTools
from lazytools.code_bridge.cli import build_parser
from lazytools.delegate import Handle, delegate, launch, pipeline_worker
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
        title=None,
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
    gate = tmp_path / "safe_merge.sh"
    gate.touch()
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", str(gate))
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("owner", "repo"))
    monkeypatch.setattr(launch, "_spawn_detached", lambda argv, log, **kw: seen.update(argv=argv, kw=kw))
    handle = launch._pipeline(options(approach="pipeline", engine="claude"))
    run = handle.rsplit("/", 1)[1]
    assert handle == f"owner/repo/{run}"
    spec = json.loads((tmp_path / ".runs" / "delegate" / "owner" / "repo" / run / "launch.json").read_text())
    assert (spec["engine"], spec["model"], spec["effort"], spec["tier"]) == ("claude", None, None, None)
    assert seen["argv"][2:4] == [
        "lazytools.delegate.pipeline_worker",
        str(tmp_path / ".runs" / "delegate" / "owner" / "repo" / run / "launch.json"),
    ]


def test_pipeline_launch_resolves_gate_once_and_worker_forwards_it(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    gate = repo / "safe_merge.sh"
    gate.touch()
    monkeypatch.chdir(repo)
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", "safe_merge.sh")
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("owner", "repo"))
    monkeypatch.setattr(launch, "_spawn_detached", lambda *args, **kwargs: None)
    handle = launch._pipeline(options(approach="pipeline", repo=str(repo), pr=17, engine="codex"))
    run = handle.rsplit("/", 1)[1]
    spec_path = tmp_path / "workspace" / ".runs" / "delegate" / "owner" / "repo" / run / "launch.json"
    spec = json.loads(spec_path.read_text())
    assert spec["gate"] == str(gate)

    seen = {}
    monkeypatch.setattr(
        pipeline_worker,
        "_run",
        lambda args, *rest, **kwargs: seen.update(args=args) or (0, {"status": "merged"}),
    )
    assert pipeline_worker.main(str(spec_path)) == 0
    assert seen["args"][2:4] == ["--gate", str(gate)]


@pytest.mark.parametrize(
    ("task", "title", "expected"),
    [
        ("## Goal\n\nFix pipeline delegation", None, "Fix pipeline delegation"),
        ("# Ship this safely", None, "Ship this safely"),
        ("## Goal\n### Scope", None, "Delegated pipeline task"),
        ("ignored", "An explicit title", "An explicit title"),
        ("x" * 200, None, "x" * 160),
    ],
)
def test_pipeline_title_rules(task, title, expected):
    assert pipeline_worker._title(task, title) == expected


@pytest.mark.parametrize(
    ("title", "message"),
    [("", "empty"), ("   ", "empty"), ("first\nsecond", "one line"), ("x" * 161, "at most 160")],
)
def test_pipeline_launch_validates_explicit_title_before_preflight(title, message):
    with pytest.raises(ValueError, match=message):
        launch._pipeline(options(approach="pipeline", title=title))


def test_delegate_forwards_title():
    with patch("lazytools.delegate.launch.launch", return_value="run") as start:
        delegate("task", "/repo", title="Explicit title")
    assert start.call_args.kwargs["title"] == "Explicit title"


def test_cli_delegate_accepts_title():
    args = build_parser().parse_args(["delegate", "task", "--repo", "/repo", "--title", "Explicit title"])
    assert args.title == "Explicit title"


def test_pipeline_progress_records_phase_step_and_pr(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_worker, "_step", lambda *args: "poll")
    pipeline_worker._progress(tmp_path, "produce", "run", {"status": "waiting"}, repository="owner/repo")
    assert json.loads((tmp_path / "status.json").read_text()) == {
        "status": "running", "phase": "produce", "step": "poll"
    }
    pipeline_worker._progress(tmp_path, "land", "17", {"status": "busy", "pr": 17}, repository="owner/repo")
    assert json.loads((tmp_path / "status.json").read_text()) == {
        "status": "running", "phase": "land", "step": "poll", "pr": 17
    }


def test_pipeline_worker_replaces_non_utf8_stderr_and_forces_utf8_child_io(tmp_path, monkeypatch):
    seen = {}

    class Process:
        stdout = []

        def wait(self):
            return 0

    def popen(*args, **kwargs):
        seen.update(kwargs)
        kwargs["stderr"].buffer.write(b"cp1252 dash: \x96")
        kwargs["stderr"].flush()
        return Process()

    monkeypatch.setattr(pipeline_worker.subprocess, "Popen", popen)
    pipeline_worker._run([], tmp_path, "produce", "run", str(tmp_path))

    status = json.loads((tmp_path / "status.json").read_text())
    assert status["status"] == "done"
    assert status["error"] == "cp1252 dash: �"
    assert seen["env"]["PYTHONUTF8"] == "1"
    assert seen["env"]["PYTHONIOENCODING"] == "utf-8"


def test_pipeline_worker_decodes_non_ascii_stdout_as_utf8(tmp_path, monkeypatch):
    popen = subprocess.Popen
    seen = {}

    def non_ascii_child(args, **kwargs):
        seen.update(kwargs)
        return popen(
            [
                args[0],
                "-c",
                "import json; print(json.dumps({'status': 'produced', 'note': 'é'}, ensure_ascii=False))",
            ],
            **kwargs,
        )

    monkeypatch.setattr(pipeline_worker.subprocess, "Popen", non_ascii_child)
    code, event = pipeline_worker._run([], tmp_path, "produce", "run", str(tmp_path))

    assert (code, event["status"], event["note"]) == (0, "produced", "é")
    assert (seen["encoding"], seen["errors"]) == ("utf-8", "replace")


def test_pipeline_launch_refuses_missing_gate_before_spawn(tmp_path, monkeypatch):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_GATE", raising=False)
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("owner", "repo"))
    monkeypatch.setattr(launch, "_spawn_detached", lambda *args, **kwargs: pytest.fail("spawned"))
    with pytest.raises(ValueError, match="Set LAZYTOOLS_PIPELINE_GATE") as error:
        launch._pipeline(options(approach="pipeline", repo=str(tmp_path)))
    assert "--gate" not in str(error.value)
    assert not (tmp_path / ".runs").exists()


def test_cloud_pipeline_launch_refuses_missing_environment_before_spawn(tmp_path, monkeypatch):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", str(gate))
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("owner", "repo"))
    monkeypatch.setattr(launch, "resolve_cloud_environment", lambda configured, repo: (_ for _ in ()).throw(
        launch.ConfigurationError("missing cloud environment")
    ))
    monkeypatch.setattr(launch, "_spawn_detached", lambda *args, **kwargs: pytest.fail("spawned"))
    with pytest.raises(ValueError, match="missing cloud environment"):
        launch._pipeline(options(approach="pipeline", where="cloud", repo=str(tmp_path)))
    assert not (tmp_path / ".runs").exists()


def test_cloud_pipeline_launch_prefers_environment_and_records_resolved_value(tmp_path, monkeypatch):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", str(gate))
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", "from-variable")
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("owner", "repo"))
    seen = []
    monkeypatch.setattr(
        launch,
        "resolve_cloud_environment",
        lambda configured, repo: seen.append((configured, repo)) or "resolved-environment",
    )
    monkeypatch.setattr(launch, "_spawn_detached", lambda *args, **kwargs: None)

    handle = launch._pipeline(options(approach="pipeline", where="cloud", repo=str(tmp_path)))
    run = handle.rsplit("/", 1)[1]

    spec = json.loads((tmp_path / ".runs" / "delegate" / "owner" / "repo" / run / "launch.json").read_text())
    assert seen == [("from-variable", tmp_path)]
    assert spec["cloud_environment"] == "resolved-environment"


@pytest.mark.parametrize("status", ["produced", "merged", "ready", "needs-decision", "waiting", "failed"])
def test_pipeline_handle_reports_driver_states(tmp_path, monkeypatch, status):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    path = tmp_path / ".runs" / "delegate" / "owner" / "repo" / "run" / "status.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"status": status}))
    assert pipeline_status("owner/repo/run")["status"] == status
    if status != "waiting":
        assert Handle("owner/repo/run", "pipeline").result()["status"] == status


@pytest.mark.parametrize(("phase", "identifier", "extra"), [("produce", "run", {}), ("land", "17", {"pr": 17})])
def test_pipeline_handle_reads_live_step_from_checkpoint(tmp_path, monkeypatch, phase, identifier, extra):
    from lazybridge import Store

    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    sidecar = tmp_path / ".runs" / "delegate" / "owner" / "repo" / "run" / "status.json"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(json.dumps({"status": "running", "phase": phase, "step": "stale", **extra}))
    state = tmp_path / ".runs" / phase / "owner" / "repo" / identifier / "state.sqlite"
    state.parent.mkdir(parents=True)
    with Store(db=str(state)) as store:
        store.write(f"{phase}:v2", {"next_step": "live-step"})

    assert pipeline_status("owner/repo/run")["step"] == "live-step"


def test_pipeline_handle_uses_sidecar_when_live_state_is_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    sidecar = tmp_path / ".runs" / "delegate" / "owner" / "repo" / "run" / "status.json"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(json.dumps({"status": "running", "phase": "produce", "step": "sidecar-step"}))
    state = tmp_path / ".runs" / "produce" / "owner" / "repo" / "run" / "state.sqlite"
    state.parent.mkdir(parents=True)
    state.write_text("not a sqlite database")

    assert pipeline_status("owner/repo/run")["step"] == "sidecar-step"


def test_pipeline_handle_does_not_stop_at_produced_when_land_follows(tmp_path, monkeypatch):
    from lazybridge import Store

    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    produce = tmp_path / ".runs" / "produce" / "owner" / "repo" / "run" / "state.sqlite"
    produce.parent.mkdir(parents=True)
    with Store(db=str(produce)) as store:
        store.write("outcome", {"status": "produced", "pr": 17})
    land = tmp_path / ".runs" / "land" / "owner" / "repo" / "17" / "state.sqlite"
    land.parent.mkdir(parents=True)
    with Store(db=str(land)) as store:
        store.write("outcome", {"status": "blocked", "reason": "gate"})
    assert pipeline_status("owner/repo/run")["status"] == "blocked"


def test_stopped_pipeline_driver_is_terminal(tmp_path, monkeypatch):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    sidecar = tmp_path / ".runs" / "delegate" / "owner" / "repo" / "run" / "status.json"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(json.dumps({"status": "stopped", "driver_status": "waiting"}))
    assert Handle("owner/repo/run", "pipeline").wait()["status"] == "stopped"


def test_pipeline_accepts_non_lazytools_origin(tmp_path, monkeypatch):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", str(gate))
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("octocat", "hello-world"))
    monkeypatch.setattr(launch, "_spawn_detached", lambda *args, **kwargs: None)

    handle = launch._pipeline(options(approach="pipeline", repo=str(tmp_path)))
    run = handle.rsplit("/", 1)[1]

    assert (tmp_path / "workspace" / ".runs" / "delegate" / "octocat" / "hello-world" / run / "launch.json").is_file()


def test_pipeline_handles_isolate_same_pr_across_repositories(tmp_path, monkeypatch):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path))
    for owner, name, status in (("one", "repo", "merged"), ("two", "repo", "blocked")):
        sidecar = tmp_path / ".runs" / "delegate" / owner / name / "17" / "status.json"
        sidecar.parent.mkdir(parents=True)
        sidecar.write_text(json.dumps({"status": status}))

    assert Handle("one/repo/17", "pipeline").status()["status"] == "merged"
    assert Handle("two/repo/17", "pipeline").status()["status"] == "blocked"


def test_pipeline_launch_normalizes_repository_directory_case(tmp_path, monkeypatch):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_GATE", str(gate))
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("Acme", "Widgets"))
    monkeypatch.setattr(launch, "_spawn_detached", lambda *args, **kwargs: None)

    handle = launch._pipeline(options(approach="pipeline", repo=str(tmp_path), pr=17, engine="codex"))

    assert handle == "acme/widgets/17"
    assert (tmp_path / "workspace" / ".runs" / "delegate" / "acme" / "widgets" / "17").is_dir()


@pytest.mark.parametrize("where", ["local", "cloud"])
@pytest.mark.parametrize("key", ["model", "effort"])
def test_pipeline_refuses_model_and_effort(monkeypatch, where, key):
    monkeypatch.setattr(launch, "checkout_github_repository", lambda repo: ("owner", "repo"))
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
    state = tmp_path / ".runs" / "produce" / "owner" / "repo" / "run" / "state.sqlite"
    state.parent.mkdir(parents=True)
    with Store(db=str(state)) as store:
        store.write("outcome", {"status": "produced", "pr": 17})
        store.write("binding", binding)
    assert launch._producing_engine(17, "owner/repo") == expected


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
