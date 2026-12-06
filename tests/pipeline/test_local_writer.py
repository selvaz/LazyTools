"""Offline tests for the local bridge writer."""

import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
from lazybridge import Store

from lazytools.pipeline import run
from lazytools.pipeline.local_writer import LocalWriter
from lazytools.pipeline.pipeline import Workflow
from lazytools.pipeline.writer import Base, ConfigurationError, NotSent, Published, RateLimited, Stop, Transient

PARENT = "1" * 40
HEAD = "2" * 40
RECEIPT = "3" * 32
OPERATION = "4" * 32
BRANCH = "codex/pipeline-v1-example"
REF = f"refs/heads/{BRANCH}"
BASE = Base("trunk", PARENT, BRANCH, None, OPERATION)


@pytest.fixture
def local(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    root = tmp_path / "run"
    root.mkdir()
    github = Mock(root=root, remote="https://github.com/selvaz/LazyTools.git")
    github.default_branch.return_value = "trunk"
    github.remote_head.return_value = None

    def git(action, *args, **kwargs):
        return CompletedProcess([], 0, HEAD.encode() if action == "rev-parse" else b"", b"")

    github.git.side_effect = git
    with Store(db=str(root / "state.sqlite")) as ledger:
        yield LocalWriter(repo, "codex", github, ledger, tmp_path / "bridge.sqlite", launch=Mock(), job=Mock())


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_submit_starts_one_detached_auto_writer(local, engine):
    local.engine = engine

    def launch(argv, *, cwd, **_):
        assert argv[1:4] == ["-m", "lazytools.code_bridge", "run"]
        assert {"--detach", "--json", "--wait-for-slot"} <= set(argv)
        assert "--strict" not in argv
        assert argv[argv.index("--where") + 1] == "local"
        assert argv[argv.index("--launch-mode") + 1] == "auto"
        assert argv[argv.index("--engine") + 1] == engine
        assert argv[argv.index("--db") + 1] == str(local.db)
        checkout = Path(argv[argv.index("--cwd") + 1])
        assert checkout.parent == cwd == local.github.root
        assert argv[argv.index("--root") + 1] == str(checkout)
        task = Path(argv[argv.index("--task") + 1].removeprefix("@"))
        prompt = task.read_text(encoding="utf-8")
        assert "Add an example." in prompt
        assert PARENT in prompt
        assert task.parent != checkout
        local.github.git.assert_any_call("switch", "--create", BRANCH, PARENT, cwd=checkout)
        local.github.git.assert_any_call(
            "fetch", "--no-tags", "--", str(local.repo_root), PARENT, cwd=checkout, allowed=None,
        )
        return CompletedProcess(argv, 0, json.dumps({"job_id": RECEIPT}).encode(), b"")

    local.launch.side_effect = launch
    assert local.submit("Add an example.", BASE) == RECEIPT
    local.launch.assert_called_once()


def done_job(local, head=HEAD):
    checkout = local.github.root / f"local-{OPERATION}-test"
    checkout.mkdir()
    local.job.return_value = {
        "status": "done", "cwd": str(checkout), "head_at_start": PARENT, "final_commit": head,
    }


@pytest.mark.parametrize("status", ["queued", "running", "awaiting_approval", "checkpoint"])
def test_poll_pending(local, status):
    local.job.return_value = {"status": status}
    assert local.poll(RECEIPT, BASE) is None
    local.job.assert_called_once_with(local.db, RECEIPT)
    local.github.git.assert_not_called()


def test_poll_publishes_finished_branch_without_force(local):
    done_job(local)
    assert local.poll(RECEIPT, BASE) == Published(BRANCH, HEAD)
    (push,) = [call for call in local.github.git.call_args_list if call.args[0] == "push"]
    assert push.args == ("push", "--no-follow-tags", "--", local.github.remote, f"{HEAD}:{REF}")
    assert Path(push.kwargs["cwd"]).parent == local.github.root


def test_poll_recovers_after_push(local):
    done_job(local)
    local.github.remote_head.return_value = HEAD
    assert local.poll(RECEIPT, BASE) == Published(BRANCH, HEAD)
    assert all(call.args[0] != "push" for call in local.github.git.call_args_list)


def test_poll_refuses_to_push_default_branch(local):
    done_job(local)
    local.github.default_branch.return_value = BRANCH
    with pytest.raises(Stop, match="Refusing to push the default branch"):
        local.poll(RECEIPT, BASE)
    assert all(call.args[0] != "push" for call in local.github.git.call_args_list)


def test_poll_stops_on_empty_job(local):
    done_job(local, PARENT)
    with pytest.raises(Stop, match="no new commits"):
        local.poll(RECEIPT, BASE)
    local.github.git.assert_not_called()


@pytest.mark.parametrize("status", ["failed", "interrupted", "partial"])
def test_poll_retries_job_failure_once_across_wakes(local, status):
    local.job.return_value = {"status": status}
    with pytest.raises(Transient, match=status):
        local.poll(RECEIPT, BASE)
    with Store(db=str(local.github.root / "state.sqlite")) as reopened:
        next_wake = LocalWriter(local.repo_root, local.engine, local.github, reopened, local.db, job=local.job)
        with pytest.raises(Stop, match=status):
            next_wake.poll(RECEIPT, BASE)
    local.github.git.assert_not_called()


def test_poll_honors_rate_limit_on_push(local):
    done_job(local)
    git = local.github.git.side_effect

    def throttled(action, *args, **kwargs):
        if action == "push":
            return CompletedProcess([], 1, b"", b"HTTP 429\nRetry-After: 30\n")
        return git(action, *args, **kwargs)

    local.github.git.side_effect = throttled
    with pytest.raises(RateLimited) as error:
        local.poll(RECEIPT, BASE)
    assert error.value.delay == 30


@pytest.mark.parametrize("args", [["produce", "example", "brief.md", "--title", "Example"], ["land", "17"]])
@pytest.mark.parametrize(("writer", "required"), [("cloud", "--repo-root"), ("local", "--repo-root")])
def test_cli_validates_the_selected_writer(args, writer, required, monkeypatch, capsys):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_REPO_ROOT", raising=False)
    writer_args = ["--writer", "local"] if writer == "local" else []
    assert run.main([*args, *writer_args]) == run.BLOCKED
    event = json.loads(capsys.readouterr().out)
    assert event["status"] == "blocked"
    assert required in event["reason"]


def test_cli_constructs_local_writer_without_cloud_environment(monkeypatch, tmp_path):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_REPO_ROOT", str(tmp_path / "source"))
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    (tmp_path / "source").mkdir()
    monkeypatch.setattr(run, "require_checkout", Mock())
    monkeypatch.setattr(run, "checkout_github_repository", Mock(return_value=("selvaz", "LazyTools")))
    monkeypatch.setattr(run, "stored_logins", Mock())
    monkeypatch.setattr(run, "preflight_github", Mock())
    monkeypatch.setattr(run, "resolve_codex", Mock(side_effect=AssertionError))
    for key in ("TEMP", "TMP", "TMPDIR"):
        monkeypatch.setenv(key, str(tmp_path))
    brief = tmp_path / "brief.md"
    brief.write_text("Add an example.", encoding="utf-8")
    plan = Mock()
    monkeypatch.setattr(run, "produce_plan", Mock(return_value=plan))
    monkeypatch.setattr(run, "invoke", Mock(return_value=run.WAITING))
    args = run.arguments([
        "produce", "example", str(brief), "--title", "Example", "--writer", "local",
        "--workspace", str(tmp_path),
    ])
    assert run.run(args) == run.WAITING
    flow = run.produce_plan.call_args.args[0]
    assert isinstance(flow.writer, LocalWriter)
    assert flow.writer.repo_root == tmp_path / "source"
    assert flow.writer.engine == "codex"
    assert flow.writer.db == tmp_path / "bridge.sqlite"


def test_cli_local_land_accepts_repo_flag_and_selects_opposite_reviewer(monkeypatch, tmp_path):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_REPO_ROOT", str(tmp_path / "other"))
    args = run.arguments([
        "land", "17", "--writer", "local", "--engine", "claude", "--repo-root", str(tmp_path),
    ])
    assert args.repo_root == tmp_path
    assert args.engine == "claude"
    assert args.reviewer == "codex"


def test_local_preflight_requires_existing_git_checkout_and_importable_bridge(monkeypatch, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("Add an example.", encoding="utf-8")
    base = ["produce", "example", str(brief), "--title", "Example", "--writer", "local", "--workspace", str(tmp_path)]
    with pytest.raises(ConfigurationError, match="existing directory"):
        run.run(run.arguments([*base, "--repo-root", str(tmp_path / "missing")]))
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(ConfigurationError, match="git checkout"):
        run.run(run.arguments([*base, "--repo-root", str(plain)]))
    assert not (tmp_path / "produce").exists() or not list((tmp_path / "produce").rglob("state.sqlite"))
    monkeypatch.setattr(run, "require_checkout", Mock())
    monkeypatch.setattr(run, "checkout_github_repository", Mock(return_value=("selvaz", "LazyTools")))
    monkeypatch.setattr(run.importlib.util, "find_spec", lambda name: None)
    with pytest.raises(ConfigurationError, match=r"lazytools.code_bridge"):
        run.run(run.arguments([*base, "--repo-root", str(tmp_path)]))


def test_require_checkout_accepts_a_git_repository(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    run.require_checkout(tmp_path)


def test_prelaunch_fetch_failure_stays_resumable(local, tmp_path):
    def git(action, *args, **kwargs):
        if action == "fetch":
            raise Transient("Git fetch failed (exit 128)")
        return CompletedProcess([], 0, b"", b"")

    local.github.git.side_effect = git
    with pytest.raises(NotSent) as error:
        local.submit("Add an example.", BASE)
    assert isinstance(error.value.cause, Transient)
    local.launch.assert_not_called()


def test_workflow_marks_prelaunch_failure_not_sent(local):
    from lazytools.pipeline import pipeline

    local.github.git.side_effect = Transient("Git rev-parse failed (exit 128)")
    flow = Workflow(local.github, local, local.store, writer_deadline=3600, writer_label="Local bridge job")
    data = {"brief": "x", "base": {"source": "trunk", "parent": PARENT, "branch": BRANCH, "expected": None,
                                   "operation": OPERATION}, "run": "example", "round": 1}
    for _ in range(2):  # both attempts stay resumable, never "unknown"
        with pytest.raises(Transient):
            flow.send(data)
        assert local.store.read(pipeline.send_key(data))["state"] == "not-sent"


def test_bridge_exit_two_refusal_is_a_configuration_error(local):
    local.launch.return_value = CompletedProcess([], 2, b"", b"engine missing")
    with pytest.raises(NotSent) as error:
        local.submit("Add an example.", BASE)
    assert isinstance(error.value.cause, ConfigurationError)


def test_launch_failure_after_start_stays_unknown(local):
    local.launch.return_value = CompletedProcess([], 1, b"", b"")
    with pytest.raises(Stop):
        local.submit("Add an example.", BASE)


def test_launcher_gets_the_original_temp(monkeypatch, tmp_path):
    original = tmp_path / "original-temp"
    original.mkdir()
    for key in run.TEMP_KEYS:
        monkeypatch.setenv(key, str(original))
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_REPO_ROOT", str(tmp_path))
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_DB", str(tmp_path / "bridge.sqlite"))
    monkeypatch.setattr(run, "require_checkout", Mock())
    monkeypatch.setattr(run, "checkout_github_repository", Mock(return_value=("selvaz", "LazyTools")))
    monkeypatch.setattr(run, "stored_logins", Mock())
    monkeypatch.setattr(run, "preflight_github", Mock())
    brief = tmp_path / "brief.md"
    brief.write_text("Add an example.", encoding="utf-8")
    monkeypatch.setattr(run, "produce_plan", Mock())
    monkeypatch.setattr(run, "invoke", Mock(return_value=run.WAITING))
    args = run.arguments(["produce", "example", str(brief), "--title", "Example", "--writer", "local",
                          "--workspace", str(tmp_path / "ws")])
    run.run(args)
    writer = run.produce_plan.call_args.args[0].writer
    for key in run.TEMP_KEYS:
        assert writer.env[key] == str(original)
        assert run.os.environ[key] != str(original)
