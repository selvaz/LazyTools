"""Regression tests for the installed runner's configuration."""

import json
from pathlib import Path
from subprocess import DEVNULL, CompletedProcess, TimeoutExpired

import pytest
from lazybridge import Store

from lazytools.pipeline import run, waker
from lazytools.pipeline.github_adapter import PR_FIELDS, GitHub
from lazytools.pipeline.pipeline import Workflow
from lazytools.pipeline.writer import Stop, Transient


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/octocat/hello-world", ("octocat", "hello-world")),
        ("git@github.com:acme/widgets.git", ("acme", "widgets")),
        ("ssh://git@github.com/acme/widgets", ("acme", "widgets")),
        ("https://github.com/acme/widgets/", ("acme", "widgets")),
    ],
)
def test_parse_github_origin(url, expected):
    assert run.parse_github_origin(url) == expected


@pytest.mark.parametrize("url", [
    "", "https://gitlab.com/acme/widgets", "https://github.com/acme/one/two",
    "https://github.com/acme/..", "https://github.com/-acme/widgets",
    "https://github.com/acme/-widgets", "https://github.com/acme/widgets//",
    "ssh://octocat@github.com/acme/widgets",
])
def test_parse_github_origin_refuses_unsupported_urls(url):
    with pytest.raises(ValueError, match="origin"):
        run.parse_github_origin(url)


def test_checkout_github_repository_refuses_missing_origin(tmp_path, monkeypatch):
    monkeypatch.setattr(
        run.subprocess, "run", lambda *args, **kwargs: CompletedProcess(args[0], 2, "", "missing"),
    )
    with pytest.raises(run.ConfigurationError, match="origin remote"):
        run.checkout_github_repository(tmp_path)


@pytest.mark.parametrize("repository", ["acme/widgets", "other/project"])
def test_adapter_uses_configured_repository(repository, tmp_path):
    calls = []

    def shell(argv, **kwargs):
        calls.append(argv)
        if argv[1:3] == ["api", f"repos/{repository}"]:
            return CompletedProcess(argv, 0, b'{"default_branch":"main"}', b"")
        if argv[1:3] == ["pr", "view"]:
            return CompletedProcess(argv, 0, json.dumps({"isCrossRepository": False}).encode(), b"")
        if argv[1:3] == ["api", "graphql"]:
            payload = [{"data": {"repository": {"object": {
                "oid": "a" * 40, "statusCheckRollup": None,
            }}}}]
            return CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")
        return CompletedProcess(argv, 2, b"== 1 item(s); review gate: REFUSED\n", b"")

    gate = tmp_path / "gate.sh"
    gate.touch()
    github = GitHub(tmp_path, gate, repository, shell=shell)
    assert github.default_branch() == "main"
    github.pr(7)
    assert github.ci("a" * 40) == []
    assert not github.gate_accepts(7, "a" * 40, 1)
    owner, name = repository.split("/")
    assert github.remote == f"https://github.com/{repository}.git"
    assert ["gh", "api", f"repos/{repository}"] in calls
    assert ["gh", "pr", "view", "7", "-R", repository, "--json", PR_FIELDS] in calls
    graphql = next(call for call in calls if call[1:3] == ["api", "graphql"])
    assert ["-f", f"owner={owner}"] == graphql[graphql.index(f"owner={owner}") - 1:graphql.index(f"owner={owner}") + 1]
    assert ["-f", f"name={name}"] == graphql[graphql.index(f"name={name}") - 1:graphql.index(f"name={name}") + 1]
    assert ["bash", gate.as_posix(), repository, "7"] in calls


def test_run_repository_is_recorded_and_refuses_a_different_repository(tmp_path):
    state = tmp_path / "state.sqlite"
    with Store(db=str(state)) as store:
        assert run.recorded_repository(store, "first-owner/first-repo") == "first-owner/first-repo"
    with Store(db=str(state)) as store, pytest.raises(Stop, match="belongs to first-owner/first-repo"):
        run.recorded_repository(store, "other-owner/other-repo")
    with Store(db=str(state)) as store:
        assert run.recorded_repository(store, "FIRST-OWNER/FIRST-REPO") == "first-owner/first-repo"


def test_same_pr_is_isolated_between_repository_run_trees(tmp_path):
    produce = run.directory(tmp_path, "produce", "owner-a", "repo-a", "run-a")
    with Store(db=str(produce / "state.sqlite")) as store:
        store.write("repository", "owner-a/repo-a")
        store.write("outcome", {"status": "produced", "pr": 17})

    land = run.directory(tmp_path, "land", "owner-b", "repo-b", "17")
    with Store(db=str(land / "state.sqlite")) as store:
        assert run.recorded_repository(store, "owner-b/repo-b") == "owner-b/repo-b"

    assert land != tmp_path / ".runs" / "land" / "17"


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


def test_cloud_environment_flag_wins_over_bridge_map(monkeypatch, tmp_path):
    monkeypatch.setattr(run._cloud, "load_config", lambda: pytest.fail("bridge config should not be loaded"))
    args = run.arguments([
        "produce", "example", "brief.md", "--title", "Example", "--cloud-environment", "from-flag",
    ])
    assert run.resolve_cloud_environment(args.cloud_environment, tmp_path) == "from-flag"


def test_cloud_environment_variable_wins_over_bridge_map(monkeypatch, tmp_path):
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", "from-variable")
    monkeypatch.setattr(run._cloud, "load_config", lambda: pytest.fail("bridge config should not be loaded"))
    args = run.arguments(["produce", "example", "brief.md", "--title", "Example"])
    assert run.resolve_cloud_environment(args.cloud_environment, tmp_path) == "from-variable"


def test_cloud_environment_uses_bridge_repo_map(monkeypatch, tmp_path):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    config = run._cloud.CloudConfig(envs={"codex": {"owner/repo": "from-map"}})
    monkeypatch.setattr(run._cloud, "load_config", lambda: config)
    monkeypatch.setattr(run._cloud, "repo_slug", lambda root: "owner/repo")
    args = run.arguments(["produce", "example", "brief.md", "--title", "Example"])
    assert run.resolve_cloud_environment(args.cloud_environment, tmp_path) == "from-map"


def test_cloud_environment_rejects_unmapped_repo(monkeypatch, tmp_path):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    monkeypatch.setattr(run._cloud, "load_config", lambda: run._cloud.CloudConfig(envs={"codex": {}}))
    monkeypatch.setattr(run._cloud, "repo_slug", lambda root: "owner/unmapped")
    args = run.arguments(["produce", "example", "brief.md", "--title", "Example"])
    with pytest.raises(run.ConfigurationError, match=r"--cloud-environment.*LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT.*cloud\.codex\.envs"):
        run.resolve_cloud_environment(args.cloud_environment, tmp_path)


def test_cloud_environment_reports_invalid_bridge_config(monkeypatch, tmp_path):
    monkeypatch.setattr(run._cloud, "repo_slug", lambda root: "owner/repo")
    invalid = lambda: (_ for _ in ()).throw(ValueError("config.toml: not valid TOML"))  # noqa: E731
    monkeypatch.setattr(run._cloud, "load_config", invalid)
    with pytest.raises(run.ConfigurationError, match=r"Cannot resolve.*not valid TOML"):
        run.resolve_cloud_environment(None, tmp_path)


@pytest.mark.parametrize("argv", [
    ["produce", "example", "brief.md", "--title", "Example"],
    ["land", "17"],
])
def test_cloud_writer_requires_repo_root_for_bridge_map(monkeypatch, argv):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_REPO_ROOT", raising=False)
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    with pytest.raises(run.ConfigurationError, match=r"--repo-root.*LAZYTOOLS_PIPELINE_REPO_ROOT"):
        run.run(run.arguments(argv))


@pytest.mark.parametrize(("argv", "next_error"), [
    (["produce", "example", "missing.md", "--title", "Example"], "readable UTF-8 brief"),
    (["land", "17"], "existing versioned safe_merge.sh"),
])
def test_cloud_writer_validates_inputs_before_resolving_bridge_map(monkeypatch, tmp_path, argv, next_error):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT", raising=False)
    seen = []
    monkeypatch.setattr(run, "resolve_cloud_environment", lambda configured, root: seen.append(root) or "mapped")
    monkeypatch.setattr(run, "require_checkout", lambda root: None)
    monkeypatch.setattr(run, "checkout_github_repository", lambda root: ("selvaz", "LazyTools"))
    with pytest.raises(run.ConfigurationError, match=next_error):
        run.run(run.arguments([*argv, "--repo-root", str(tmp_path)]))
    assert seen == []


def test_pipeline_default_workspace_is_independent_of_cwd(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setattr(run.Path, "home", lambda: home)
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_WORKSPACE", raising=False)
    expected = home / ".lazytools" / "pipeline"
    for location in ("first", "second"):
        cwd = tmp_path / location
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        assert run.arguments(["land", "17"]).workspace.resolve() == expected
        assert run.arguments(["produce", "example", "brief.md", "--title", "Example"]).workspace.resolve() == expected
        assert run.arguments(["decide", "example", "--not-sent"]).workspace.resolve() == expected


def test_writer_deadline_defaults_and_overrides(monkeypatch):
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_WRITER_DEADLINE", raising=False)
    assert run.arguments(["land", "17"]).writer_deadline == 10800
    monkeypatch.setenv("LAZYTOOLS_PIPELINE_WRITER_DEADLINE", "3600")
    produce = ["produce", "example", "brief.md", "--title", "Example"]
    assert run.arguments(produce).writer_deadline == 3600
    assert run.arguments([*produce, "--writer-deadline", "20"]).writer_deadline == 20
    with pytest.raises(SystemExit):
        run.arguments([*produce, "--writer-deadline", "0"])


def test_pipeline_waker_keeps_workspace_option_and_runner_exit(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(Path(run.__file__).resolve().parents[2]))
    db = tmp_path / "other" / ".runs" / "produce" / "owner" / "repo" / "pending" / "state.sqlite"
    db.parent.mkdir(parents=True)
    key = "send:pending:0"
    with Store(db=str(db)) as store:
        store.write(key, {"state": "unknown"})
    assert waker.main(["decide", "pending", "--not-sent", "--workspace", "other"]) == run.DONE
    event = json.loads(capsys.readouterr().out)
    assert (event["status"], event["key"], event["choice"]) == ("decided", key, "not-sent")
    with Store(db=str(db)) as store:
        assert store.read(key)["state"] == "not-sent"


def test_decide_requires_repository_when_same_run_is_pending_in_two_repositories(tmp_path, capsys):
    for owner in ("one", "two"):
        db = tmp_path / ".runs" / "produce" / owner / "repo" / "pending" / "state.sqlite"
        db.parent.mkdir(parents=True)
        with Store(db=str(db)) as store:
            store.write("send:pending:0", {"state": "unknown"})

    with pytest.raises(Stop, match="pass --repository"):
        run.decide(tmp_path, "pending", None)
    assert run.decide(tmp_path, "pending", None, "TWO/REPO") == run.DONE
    assert json.loads(capsys.readouterr().out)["status"] == "decided"
    with Store(db=str(tmp_path / ".runs" / "produce" / "one" / "repo" / "pending" / "state.sqlite")) as store:
        assert store.read("send:pending:0")["state"] == "unknown"


def test_pipeline_resolves_bash_and_passes_posix_gate_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(run.shutil, "which", {"git-bash": "bin/bash"}.get)
    gate = tmp_path / "gate scripts" / "preview.sh"
    gate.parent.mkdir()
    gate.touch()
    calls = []

    def shell(argv, *, cwd):
        calls.append((argv, cwd))
        return CompletedProcess(argv, 2, b"== 1 item(s); review gate: REFUSED\n")

    github = GitHub(tmp_path, gate, "selvaz/LazyTools", bash=run.resolve_bash("git-bash"), shell=shell)
    assert not github.gate_accepts(17, "a" * 40, 1)
    assert calls == [([str(tmp_path / "bin" / "bash"), gate.as_posix(), "selvaz/LazyTools", "17"], tmp_path)]


def test_pipeline_rejects_windows_wsl_bash(monkeypatch, tmp_path):
    monkeypatch.setattr(run.sys, "platform", "win32")
    git_bash = tmp_path / "git-bash.exe"
    monkeypatch.setattr(run.shutil, "which", {"bash": r"c:\WINDOWS\SYSTEM32\BASH.EXE", "git-bash": str(git_bash)}.get)
    with pytest.raises(Stop, match=r"WSL.*--bash.*LAZYTOOLS_PIPELINE_BASH"):
        run.resolve_bash(None)
    assert run.resolve_bash("git-bash") == str(git_bash)


def test_gate_preview_without_verdict_is_retryable(tmp_path):
    gate = tmp_path / "safe_merge.sh"
    gate.touch()

    def shell(argv, **kwargs):
        return CompletedProcess(argv, 2, b"", b"could not execute GitHub CLI")

    with pytest.raises(Transient, match="preview did not report a verdict"):
        GitHub(tmp_path, gate, "selvaz/LazyTools", shell=shell).gate_accepts(17, "a" * 40, 1)


@pytest.mark.parametrize(("failure", "reason"), [
    ("gate", "existing versioned safe_merge.sh"),
    ("bash", "Bash was not found"),
    ("reviewer", "Codex reviewer build changed"),
])
def test_land_setup_error_leaves_workspace_untouched(monkeypatch, tmp_path, capsys, failure, reason):
    workspace = tmp_path / "workspace"
    gate = tmp_path / "safe_merge.sh"
    if failure != "gate":
        gate.touch()
    binary = tmp_path / "codex"
    binary.write_bytes(b"unqualified executable")
    monkeypatch.delenv("LAZYTOOLS_PIPELINE_CODEX_SHA256", raising=False)
    monkeypatch.setattr(run.shutil, "which", lambda _: None if failure == "bash" else str(tmp_path / "bash"))
    monkeypatch.setattr(run, "resolve_codex", lambda: str(binary))
    monkeypatch.setattr(run, "require_checkout", lambda root: None)
    monkeypatch.setattr(run, "checkout_github_repository", lambda root: ("selvaz", "LazyTools"))
    assert run.main([
        "land", "17", "--workspace", str(workspace), "--repo-root", str(tmp_path), "--cloud-environment", "test",
        "--gate", str(gate), "--reviewer", "codex",
    ]) == run.BLOCKED
    assert reason in json.loads(capsys.readouterr().out)["reason"]
    assert not workspace.exists()


@pytest.mark.parametrize(("failure", "reason", "exit_code"), [
    ("git", "Git executable was not found", run.BLOCKED),
    ("gh", "GitHub CLI (gh) was not found", run.BLOCKED),
    ("auth", "gh auth login --hostname github.com", run.BLOCKED),
    ("timeout", "Timed out checking the stored GitHub CLI credential", run.WAITING),
    ("network", "GitHub api", run.WAITING),
])
def test_github_preflight_separates_local_credentials_from_api_failures(
    monkeypatch, tmp_path, capsys, failure, reason, exit_code,
):
    workspace = tmp_path / "workspace"
    brief = tmp_path / "brief.md"
    brief.write_text("Change the fixture.", encoding="utf-8")
    monkeypatch.setattr(run.shutil, "which", lambda tool: None if tool == failure else str(tmp_path / tool))
    monkeypatch.setattr(run, "resolve_codex", lambda: "codex")
    monkeypatch.setattr(run, "require_checkout", lambda root: None)
    monkeypatch.setattr(run, "checkout_github_repository", lambda root: ("selvaz", "LazyTools"))
    environment = dict(run.os.environ, GH_TOKEN="ambient-test-token", GITHUB_TOKEN="other-test-token")
    monkeypatch.setattr(run.os, "environ", environment)
    calls = []

    def shell(argv, **kwargs):
        calls.append(argv)
        assert "GH_TOKEN" not in environment
        assert "GITHUB_TOKEN" not in environment
        assert environment["GH_PROMPT_DISABLED"] == "1"
        if argv[1] == "api":
            assert failure == "network"
            return CompletedProcess(argv, 1, b"", b"lookup api.github.com: i/o timeout")
        assert not workspace.exists()
        assert kwargs == {"stdout": DEVNULL, "stderr": DEVNULL, "timeout": 30}
        if failure == "timeout":
            raise TimeoutExpired(argv, 30)
        return CompletedProcess(argv, int(failure == "auth"))

    monkeypatch.setattr(run.subprocess, "run", shell)
    code = run.main(["produce", "example", str(brief), "--title", "Example",
                     "--workspace", str(workspace), "--repo-root", str(tmp_path), "--cloud-environment", "test"])
    assert code == exit_code
    event = json.loads(capsys.readouterr().out)
    assert event["status"] == ("waiting" if exit_code == run.WAITING else "blocked")
    assert reason in event["reason"]
    assert workspace.exists() == (failure == "network")
    expected = [] if failure in {"git", "gh"} else [[str(tmp_path / "gh"), "auth", "token", "--hostname", "github.com"]]
    if failure == "network":
        expected.append(["gh", "api", "repos/selvaz/lazytools"])
    assert calls == expected


def test_gate_removed_after_preflight_does_not_make_plan_terminal(tmp_path, capsys):
    gate = tmp_path / "safe_merge.sh"

    def shell(argv, *, cwd):
        return CompletedProcess(argv, 2, b"== 1 item(s); review gate: REFUSED\n")

    github = GitHub(tmp_path, gate, "selvaz/LazyTools", shell=shell)
    with Store(db=str(tmp_path / "state.sqlite")) as store:
        flow = Workflow(github, None, store)

        def verify_gate(data):
            github.gate_accepts(data["pr"], "a" * 40, 1)
            store.write("outcome", {"status": "resumed"})
            return data

        plan = flow.plan("land", flow.step(verify_gate))
        assert run.invoke(plan, store, {"pr": 17}) == run.BLOCKED
        assert "safe_merge.sh is missing" in json.loads(capsys.readouterr().out)["reason"]
        assert store.read("terminal") is None
        gate.touch()
        assert run.invoke(plan, store, {"pr": 17}) == run.DONE
        assert json.loads(capsys.readouterr().out)["status"] == "resumed"
