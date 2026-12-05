"""Cloud dispatch (``run --where cloud``): offline, against a fake ``codex`` executable.

The fake CLI is a small Python script reached through ``CODEX_BIN``. It logs
every call (argv + cwd) to a JSONL file, prints a task URL for ``cloud exec``,
the contents of a status file for ``cloud status``, a canned unified diff for
``cloud diff``, and for ``cloud apply`` writes the change into its working
directory -- which is how the tests prove ``apply`` ran in a separate worktree.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import textwrap
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_bridge_test_helpers import write_native_python_executable, write_python_executable
from lazytools.code_bridge import _cloud, _cloud_preflight, _cloud_stop, _concurrency, _jobs, _store, cli
from lazytools.code_bridge._concurrency import EngineSlot
from lazytools.code_bridge._preamble import WRITER_PREAMBLE

TASK_URL = "https://chatgpt.com/codex/tasks/task_e_abc123"


@pytest.mark.parametrize("operation", ["diff", "apply"])
@pytest.mark.parametrize("first_duration", [10.0, 299.0])
def test_provider_retries_respect_total_timeout(monkeypatch, tmp_path, operation, first_duration):
    now = [0.0]
    timeouts = []
    monkeypatch.setattr(_cloud.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(_cloud.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    monkeypatch.setattr(_cloud, "_codex_argv", lambda: ["codex"])

    def run(_argv, **kwargs):
        timeouts.append(kwargs["timeout"])
        if len(timeouts) == 1:
            now[0] += first_duration
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 503")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(_cloud.subprocess, "run", run)
    prov = _cloud.CodexCloud()
    def call():
        if operation == "diff":
            return _cloud._completed_task_diff(prov, {"cloud_handle": "task", "status": "done"})
        return _cloud._retry_transient_provider_call(
            lambda timeout: prov.apply("task", worktree=tmp_path, timeout=timeout)
        )

    if first_duration == 299.0:
        with pytest.raises(_cloud.CloudError, match="503"):
            call()
        assert timeouts == [300.0]
    else:
        assert call() == "ok"
        assert timeouts == [300.0, 289.0]


def test_provider_retry_stops_after_backoff_overshoots_deadline(monkeypatch):
    now = [0.0]
    timeouts = []
    last_error = _cloud.CloudError("HTTP 503")
    monkeypatch.setattr(_cloud.time, "monotonic", lambda: now[0])

    def sleep(delay):
        now[0] += delay + (2.0 if delay == 2.0 else 0.0)

    def call(timeout):
        timeouts.append(timeout)
        now[0] += 148.0
        raise last_error

    monkeypatch.setattr(_cloud.time, "sleep", sleep)
    with pytest.raises(_cloud.CloudError) as caught:
        _cloud._retry_transient_provider_call(call)
    assert caught.value is last_error
    assert timeouts == [300.0, 151.0]


def test_apply_timeout_is_not_retried_after_partial_change(tmp_path):
    calls = 0

    def call(_timeout):
        nonlocal calls
        calls += 1
        (tmp_path / "partial.txt").write_text("partial\n", encoding="utf-8")
        raise _cloud.CloudError("request timed out")

    with pytest.raises(_cloud.CloudError, match=r"not retried.*partially changed"):
        _cloud._retry_transient_provider_call(call, retry_timeouts=False)
    assert calls == 1
    assert (tmp_path / "partial.txt").is_file()


def test_path_containing_500_is_not_retried():
    calls = 0

    def call(_timeout):
        nonlocal calls
        calls += 1
        raise _cloud.CloudError("cannot open /tmp/build-500/output.patch")

    with pytest.raises(_cloud.CloudError, match="build-500"):
        _cloud._retry_transient_provider_call(call)
    assert calls == 1


FAKE_CODEX = textwrap.dedent(
    """
    import argparse, json, os, re, sys
    from pathlib import Path

    args = sys.argv[1:]
    stdin = sys.stdin.read() if args[:2] == ["cloud", "exec"] else ""
    with open(os.environ["FAKE_CODEX_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": args, "cwd": os.getcwd(), "stdin": stdin}) + "\\n")
    if args[:1] != ["cloud"]:
        sys.exit(64)
    verb = args[1]
    if verb != "apply" and os.environ.get("FAKE_CODEX_ERROR_LOG"):
        Path("error.log").write_text("account_id=acct-secret\\n", encoding="utf-8")
    if verb == "exec":
        parser = argparse.ArgumentParser(allow_abbrev=False)
        for option in ("-c", "--config", "--env", "--attempts", "--enable", "--disable", "--branch"):
            parser.add_argument(option)
        parser.parse_args(args[2:])
    if verb == "apply" and os.environ.get("FAKE_CODEX_PARTIAL"):
        Path("half_applied.txt").write_text("partial\\n", encoding="utf-8")
        print("apply failed midway", file=sys.stderr)
        sys.exit(1)
    if os.environ.get("FAKE_CODEX_FAIL") == verb:
        print("boom: " + verb, file=sys.stderr)
        sys.exit(1)
    if verb == "diff" and os.environ.get("FAKE_CODEX_NO_DIFF_ERROR"):
        print(f"No diff available for task {args[2]}", file=sys.stderr)
        sys.exit(1)
    if verb == "exec":
        counter = Path(os.environ["FAKE_CODEX_LOG"] + ".n")
        n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(n))
        url = os.environ["FAKE_CODEX_URL"] + ("" if n == 1 else str(n))
        print("Submitted task. View it at " + url)
    elif verb == "list":
        print(Path(os.environ["FAKE_CODEX_LIST"]).read_text(encoding="utf-8"), end="")
    elif verb == "status":
        # A per-task status file (<status file>.<last url segment>) wins over the shared one.
        per_task = Path(os.environ["FAKE_CODEX_STATUS"] + "." + args[2].rsplit("/", 1)[-1])
        text = (per_task if per_task.exists() else Path(os.environ["FAKE_CODEX_STATUS"])).read_text(encoding="utf-8")
        print(text, end="")
        # Like the real CLI: a task that ended in ERROR exits 1 (and still prints its status).
        if re.search(r"(?im)^\\s*(?:\\[error\\]|.*\\bstatus\\s*[:=]\\s*\\[?error\\b)", text):
            sys.exit(1)
    elif verb == "diff" and os.environ.get("FAKE_CODEX_DIFF"):
        print(Path(os.environ["FAKE_CODEX_DIFF"]).read_text(encoding="utf-8"), end="")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "space":
        print("diff --git a/with space.txt b/with space.txt")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "rename":
        print("diff --git a/README.md b/RENAMED.md")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "delete":
        print("diff --git a/README.md b/README.md")
        print("deleted file mode 100644")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "rename-modify":
        print("diff --git a/README.md b/docs/GUIDE.md")
        print("similarity index 60%")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "ignored":
        print("diff --git a/data/endpoints.yaml b/data/endpoints.yaml")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "literal-pathspec":
        print("diff --git a/:(glob)*.secret b/:(glob)*.secret")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "file-to-directory":
        print("diff --git a/pkg/authority.py b/pkg/authority.py")
        print("diff --git a/pkg/authority/__init__.py b/pkg/authority/__init__.py")
        print("diff --git a/pkg/authority/rules.py b/pkg/authority/rules.py")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "directory-to-file":
        print("diff --git a/pkg/authority/__init__.py b/pkg/authority/__init__.py")
        print("diff --git a/pkg/authority/rules.py b/pkg/authority/rules.py")
        print("diff --git a/pkg/authority.py b/pkg/authority.py")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") == "file-to-directory-ignored":
        print("diff --git a/config b/config/settings")
    elif verb == "diff" and os.environ.get("FAKE_CODEX_SHAPE") in ("symlink", "mixed-symlink"):
        print("diff --git a/dangling-link b/dangling-link")
        if os.environ.get("FAKE_CODEX_SHAPE") == "mixed-symlink":
            print("diff --git a/regular.txt b/regular.txt")
    elif verb == "diff":
        print("diff --git a/cloud_change.txt b/cloud_change.txt")
        print("new file mode 100644")
        print("--- /dev/null")
        print("+++ b/cloud_change.txt")
        print("@@ -0,0 +1 @@")
        print("+applied by cloud")
    elif verb == "apply":
        shape = os.environ.get("FAKE_CODEX_SHAPE")
        if shape == "space":
            Path("with space.txt").write_text("spaced\\n", encoding="utf-8")
        elif shape == "rename":
            Path("README.md").rename("RENAMED.md")
        elif shape == "delete":
            Path("README.md").unlink()
        elif shape == "rename-modify":
            Path("docs").mkdir(exist_ok=True)
            Path("docs/GUIDE.md").write_text(Path("README.md").read_text(encoding="utf-8") + "more\\n", encoding="utf-8")
            Path("README.md").unlink()
        elif shape == "ignored":
            Path("data").mkdir(exist_ok=True)
            Path("data/endpoints.yaml").write_text("endpoint: public\\n", encoding="utf-8")
        elif shape == "literal-pathspec":
            Path(":(glob)*.secret").write_text("provider output\\n", encoding="utf-8")
            Path("x.secret").write_text("unrelated ignored file\\n", encoding="utf-8")
        elif shape == "file-to-directory":
            Path("pkg/authority.py").unlink()
            Path("pkg/authority").mkdir()
            Path("pkg/authority/__init__.py").write_text("from .rules import allow\\n", encoding="utf-8")
            Path("pkg/authority/rules.py").write_text("allow = True\\n", encoding="utf-8")
        elif shape == "directory-to-file":
            Path("pkg/authority/__init__.py").unlink()
            Path("pkg/authority/rules.py").unlink()
            Path("pkg/authority").rmdir()
            Path("pkg/authority.py").write_text("allow = False\\n", encoding="utf-8")
        elif shape == "file-to-directory-ignored":
            Path("config").unlink()
            Path("config").mkdir()
            Path("config/settings").write_text("theme=dark\\n", encoding="utf-8")
            Path("config/token.secret").write_text("not-provider-output\\n", encoding="utf-8")
        elif shape in ("symlink", "mixed-symlink"):
            Path("dangling-link").symlink_to("missing-target")
            if shape == "mixed-symlink":
                Path("regular.txt").write_text("regular\\n", encoding="utf-8")
        elif shape == "bridge-artifacts":
            bridge = Path(".bridge")
            bridge.mkdir(exist_ok=True)
            (bridge / "job.json").write_text('{"credential": "never commit"}\\n', encoding="utf-8")
            (bridge / "report.md").write_text("provider report\\n", encoding="utf-8")
            (bridge / "modified.txt").write_text("provider changed this\\n", encoding="utf-8")
            (bridge / "deleted.txt").unlink()
            Path("cloud_change.txt").write_text("applied by cloud\\n", encoding="utf-8")
        elif not os.environ.get("FAKE_CODEX_NOCHANGE"):
            Path("cloud_change.txt").write_text("applied by cloud\\n", encoding="utf-8")
        if os.environ.get("FAKE_CODEX_ERROR_LOG"):
            Path("error.log").write_text("account_id=acct-secret\\n", encoding="utf-8")
        if os.environ.get("FAKE_CODEX_UNEXPECTED"):
            Path("unexpected.tmp").write_text("tool scratch\\n", encoding="utf-8")
        print("Applied task " + args[2] + " to the working tree")
    else:
        sys.exit(65)
    """
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    """A git repo with an origin remote, a fake codex CLI, and an env mapping for the repo."""
    tools = tmp_path / "tools"
    tools.mkdir()
    exe = write_python_executable(tools, "codex", FAKE_CODEX)
    log = tmp_path / "codex-calls.jsonl"
    status_file = tmp_path / "status.txt"
    status_file.write_text("Task status: pending\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_BIN", str(exe))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(log))
    monkeypatch.setenv("FAKE_CODEX_URL", TASK_URL)
    monkeypatch.setenv("FAKE_CODEX_STATUS", str(status_file))
    monkeypatch.delenv("FAKE_CODEX_FAIL", raising=False)
    monkeypatch.delenv("FAKE_CODEX_PARTIAL", raising=False)
    monkeypatch.delenv("FAKE_CODEX_DIFF", raising=False)
    monkeypatch.delenv("FAKE_CODEX_NO_DIFF_ERROR", raising=False)
    monkeypatch.delenv("FAKE_CODEX_NOCHANGE", raising=False)
    monkeypatch.delenv("FAKE_CODEX_ERROR_LOG", raising=False)
    monkeypatch.delenv("FAKE_CODEX_UNEXPECTED", raising=False)
    list_file = tmp_path / "list.json"
    list_file.write_text("[]", encoding="utf-8")
    monkeypatch.setenv("FAKE_CODEX_LIST", str(list_file))
    for key, value in {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }.items():
        monkeypatch.setenv(key, value)

    repo = tmp_path / "work" / "widgets"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "init")
    # A real, fetchable origin (a bare repo at .../acme/widgets.git, so the
    # slug still reads "acme/widgets"): submit records its tip as base_commit,
    # which apply requires.
    origin = tmp_path / "remotes" / "acme" / "widgets.git"
    origin.parent.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(repo, "remote", "add", "origin", origin.as_posix())
    bridge = repo / ".bridge"
    bridge.mkdir()
    (bridge / "cloud-preflight.json").write_text(json.dumps({
        "revision": "test-manifest-1",
        "environments": {"env_widgets": {
            "revision": "test-environment-1", "network": False,
            "attested_on": datetime.now(UTC).date().isoformat(),
            "repositories": [], "imports": [],
        }},
    }), encoding="utf-8")
    _git(repo, "add", ".bridge/cloud-preflight.json")
    _git(repo, "commit", "-q", "-m", "cloud manifest")
    # Seed the local origin and its tracking ref in runners that disable pushes.
    _git(origin, "fetch", "-q", repo.as_posix(), "refs/heads/main:refs/heads/main")
    _git(repo, "fetch", "-q", "origin")

    with open(os.environ[_concurrency.CONFIG_ENV], "a", encoding="utf-8") as fh:
        fh.write('\n[cloud.codex.envs]\n"acme/widgets" = "env_widgets"\n')

    class Ctx:
        pass

    ctx = Ctx()
    ctx.repo, ctx.log, ctx.status_file = repo, log, status_file
    ctx.db = tmp_path / "work" / "store.sqlite"
    ctx.root = tmp_path / "work"
    ctx.calls = lambda: [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    ctx.set_status = lambda text: status_file.write_text(text, encoding="utf-8")
    ctx.list_file = list_file
    return ctx


def _run_cloud(ctx, *extra: str) -> int:
    return cli.main(
        ["run", "--where", "cloud", "--engine", "codex", "--cwd", str(ctx.repo), "--root", str(ctx.root),
         "--task", "Add a feature", "--no-brief-check", "--db", str(ctx.db), "--allow-cloud", *extra]
    )


def _set_cloud_config(text: str) -> None:
    path = Path(os.environ[_concurrency.CONFIG_ENV])
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_run_warns_and_launches_when_preflight_manifest_is_missing(cloud, capsys):
    (cloud.repo / ".bridge/cloud-preflight.json").unlink()
    assert _run_cloud(cloud) == 0
    assert "warning: cloud preflight advisory" in capsys.readouterr().err
    assert len(cloud.calls()) == 1


def test_run_warns_when_requested_network_mismatches_manifest(cloud, capsys):
    assert _run_cloud(cloud, "--network", "on") == 0
    assert "requested network on" in capsys.readouterr().err
    assert len(cloud.calls()) == 1


def _probe_block(*, imports=None, repositories=None):
    evidence = {"network": False, "python_version": "3.12.4", "imports": imports or {},
                "repositories": repositories or {}}
    return f"```json\n{json.dumps(evidence)}\n```"


def test_cloud_preflight_probe_bootstraps_from_report_diff(cloud, tmp_path, monkeypatch, capsys):
    path = cloud.repo / _cloud_preflight.MANIFEST
    path.unlink()
    (cloud.repo / "pyproject.toml").write_text(
        '[project]\ndependencies = ["httpx", "private-lib @ git+https://github.com/acme/private-lib.git@v1"]\n',
        encoding="utf-8",
    )
    _git(cloud.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(cloud.repo, "switch", "-c", "local-only")
    cloud.set_status("Title: Cloud preflight probe\nStatus: ready\n")
    block = _probe_block(imports={"httpx": True, "private_lib": False}, repositories={"acme/private-lib": False})
    diff = tmp_path / "probe.diff"
    diff.write_text(
        "diff --git a/.bridge/report.md b/.bridge/report.md\nnew file mode 100644\n"
        "--- /dev/null\n+++ b/.bridge/report.md\n@@ -0,0 +1,3 @@\n"
        + "".join(f"+{line}\n" for line in block.splitlines()), encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_CODEX_DIFF", str(diff))

    assert cli.main(["cloud-preflight", "probe", "--repo", str(cloud.repo), "--network", "on", "--db", str(cloud.db)]) == 0
    out, err = capsys.readouterr()
    assert "unavailable imports: private_lib" in out
    assert "unavailable repositories: acme/private-lib" in out
    assert "expected network on, observed off" in err
    entry = json.loads(path.read_text(encoding="utf-8"))["environments"]["env_widgets"]
    assert entry["network"] is False
    assert entry["imports"] == ["httpx"] and entry["repositories"] == []
    job_id = entry["reported_by"].removeprefix("probe:")
    assert f"waiting for probe {job_id}" in out
    assert not (cloud.repo / ".bridge/report.md").exists()
    submit, status, fetch = cloud.calls()
    assert submit["argv"] == [
        "cloud", "exec", "--env", "env_widgets", "--branch", "main"
    ]
    assert Path(submit["cwd"]).resolve() == cloud.repo.resolve()
    assert cloud.repo != Path(status["cwd"]) and cloud.repo not in Path(status["cwd"]).parents
    assert cloud.repo != Path(fetch["cwd"]) and cloud.repo not in Path(fetch["cwd"]).parents
    assert status["argv"][1] == "status" and fetch["argv"][1] == "diff"
    assert 'Import names to test: ["httpx", "private_lib"]' in submit["stdin"]
    assert "https://pypi.org/" in submit["stdin"]
    assert _cloud_preflight.check(
        repo="acme/widgets", env_id="env_widgets", brief="Required imports: httpx", root=cloud.repo,
    ).eligible


def test_cloud_preflight_probe_rejects_prose_around_block_without_overwriting(cloud, capsys):
    path = cloud.repo / _cloud_preflight.MANIFEST
    original = path.read_bytes()
    cloud.set_status("Status: ready\nExtra text\n" + _probe_block())

    assert cli.main(["cloud-preflight", "probe", "--repo", str(cloud.repo), "--db", str(cloud.db)]) == 1
    assert "single fenced JSON block" in capsys.readouterr().err
    assert path.read_bytes() == original


def test_cloud_preflight_probe_all_waits_for_each_mapping(cloud, tmp_path, monkeypatch, capsys):
    origin = tmp_path / "remotes" / "acme" / "other.git"
    _git(cloud.repo, "clone", "-q", "--bare", ".", str(origin))
    second = cloud.root / "checkout-with-a-different-name"
    _git(cloud.root, "clone", "-q", origin.as_posix(), str(second))
    _set_cloud_config('"acme/other" = "env_other"\n')
    monkeypatch.setenv("LAZYTOOLS_CODE_ROOT", str(cloud.root))
    cloud.set_status("Status: ready\n" + _probe_block())

    assert cli.main(["cloud-preflight", "probe", "--all", "--db", str(cloud.db)]) == 0
    assert [call["argv"][1] for call in cloud.calls()] == ["exec", "status", "exec", "status"]
    assert [call["argv"][3] for call in cloud.calls()[::2]] == ["env_other", "env_widgets"]
    assert capsys.readouterr().out.count("wrote") == 2
    for repo, env_id in [(second, "env_other"), (cloud.repo, "env_widgets")]:
        data = json.loads((repo / _cloud_preflight.MANIFEST).read_text(encoding="utf-8"))
        assert data["environments"][env_id]["reported_by"].startswith("probe:")


# --------------------------------------------------------------------------- #
# config / mapping
# --------------------------------------------------------------------------- #


def test_missing_mapping_fails_with_create_environment_hint(cloud, capsys):
    _git(cloud.repo, "remote", "set-url", "origin", "https://github.com/acme/other.git")
    code = _run_cloud(cloud)
    err = capsys.readouterr().err
    assert code == 2
    assert "no Codex Cloud environment is mapped for acme/other" in err
    assert "[cloud.codex.envs]" in err
    assert "--where local" in err and '[cloud] unmapped = "local"' in err
    assert '"acme/other" = "<env id>"' in err
    assert cloud.calls() == []  # nothing submitted
    store = _store.build_store(cloud.db)
    assert _store.all_job_records(store) == []  # nothing recorded


def test_config_rejects_bad_cloud_keys(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text("[cloud]\nconcurrency = -1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="concurrency must be an integer"):
        _cloud.load_config(path)
    path.write_text("[cloud]\nbogus = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown key 'bogus'"):
        _cloud.load_config(path)
    path.write_text('[cloud.codex.envs]\n"not-a-slug" = "env"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="is not 'owner/name'"):
        _cloud.load_config(path)
    path.write_text('[cloud]\nconcurrency = 2\n[cloud.codex.envs]\n"Acme/Widgets" = "env_x"\n', encoding="utf-8")
    config = _cloud.load_config(path)
    assert config.concurrency == 2
    assert config.envs == {"codex": {"acme/widgets": "env_x"}}
    # The [cloud] table must not break the existing [concurrency] loader.
    assert _concurrency.load_config(path).limits["codex"] == 1


def test_default_cloud_concurrency_is_four(tmp_path):
    assert _cloud.load_config(tmp_path / "missing.toml").concurrency == 4


@pytest.mark.parametrize(
    "url",
    [
        "git@github.com:acme/widgets.git",
        "https://github.com/acme/widgets.git",
        "https://github.com/acme/widgets",
        "ssh://git@github.com/acme/widgets.git",
        "http://127.0.0.1:8080/git/acme/widgets",
    ],
)
def test_parse_remote(url):
    assert _cloud.parse_remote(url) == "acme/widgets"


# --------------------------------------------------------------------------- #
# submit
# --------------------------------------------------------------------------- #


def test_submit_refuses_a_branch_missing_on_origin(cloud, capsys):
    code = _run_cloud(cloud, "--branch", "task/n11", "--json")
    assert code == 2
    err = capsys.readouterr().err
    assert "task/n11" in err and "does not exist on the 'origin' remote" in err and "base branch" in err
    assert cloud.calls() == []  # nothing reached the cloud CLI


def test_submit_stores_handle_and_where_cloud(cloud, capsys):
    _git(cloud.repo, "push", "-q", "origin", "main:refs/heads/feature-x")
    code = _run_cloud(cloud, "--branch", "feature-x", "--json")
    assert code == 0
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["where"] == "cloud"
    assert payload["cloud_handle"] == TASK_URL
    assert payload["status"] == "running"
    assert payload["repo"] == "acme/widgets" and payload["env_id"] == "env_widgets"

    (call,) = cloud.calls()
    argv = call["argv"]
    # The brief travels on stdin, never as a command-line argument.
    assert argv == [
        "cloud", "exec", "--env", "env_widgets", "--branch", "feature-x"
    ]
    assert Path(call["cwd"]).resolve() == cloud.repo.resolve()
    assert call["stdin"].startswith(WRITER_PREAMBLE + "\n\n" + _cloud.CLOUD_PREAMBLE)
    assert call["stdin"].endswith("Add a feature" + _cloud.CLOUD_REPORT_SUFFIX)

    store = _store.build_store(cloud.db)
    job = _jobs.find_job(store, _store.build_job_registry(store), payload["job_id"])
    assert job["where"] == "cloud" and job["cloud_handle"] == TASK_URL
    assert job["status"] == "running" and job["engine"] == "codex"


def test_submit_passes_a_long_brief_on_stdin(cloud, capsys):
    # Windows caps a command line at ~32K characters; a 40K brief must still submit.
    brief = cloud.root / "brief.md"
    brief.write_text("# Goal\n\n" + "x" * 40_000 + "\nEND-OF-BRIEF\n", encoding="utf-8")
    assert _run_cloud(cloud, "--task", "@" + str(brief)) == 0
    (call,) = cloud.calls()
    assert len(call["argv"]) == 6
    assert "END-OF-BRIEF" in call["stdin"] and len(call["stdin"]) > 40_000


def test_submit_defaults_branch_to_current(cloud, capsys):
    assert _run_cloud(cloud) == 0
    out = capsys.readouterr().out
    assert "cloud: codex task " + TASK_URL in out
    assert cloud.calls()[0]["argv"][5] == "main"


def test_submit_failure_is_recorded_failed(cloud, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_CODEX_FAIL", "exec")
    assert _run_cloud(cloud) == 2
    assert "codex cloud exec exited 1" in capsys.readouterr().err
    store = _store.build_store(cloud.db)
    (record,) = _store.all_job_records(store)
    assert record["status"] == "failed" and record["where"] == "cloud"
    assert _cloud.active_jobs(store) == []  # a failed submit frees its place


def test_cloud_ignores_session_and_detach(cloud, capsys):
    assert _run_cloud(cloud, "--session", "s1", "--detach") == 0
    warnings = [line for line in capsys.readouterr().err.splitlines() if line.startswith("warning:")]
    assert warnings == ["warning: --session and --detach are ignored for cloud jobs"]
    assert len(cloud.calls()) == 1


def test_cloud_still_requires_explicit_engine(cloud, capsys):
    assert cli.main(["run", "--where", "cloud", "--allow-cloud", "--tier", "basic", "--cwd", str(cloud.repo),
                     "--task", "x"]) == 2
    assert "requires an explicit --engine" in capsys.readouterr().err
    assert cloud.calls() == []


def test_claude_cloud_requires_a_routine_before_starting_provider_cli(cloud, capsys, monkeypatch):
    monkeypatch.setenv("CLAUDE_BIN", str(cloud.root / "no-such-claude"))
    code = cli.main(
        ["run", "--where", "cloud", "--engine", "claude", "--cwd", str(cloud.repo), "--root", str(cloud.root),
         "--task", "x", "--no-brief-check", "--db", str(cloud.db), "--allow-cloud"]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "require a routine API trigger" in err and "default_routine" in err
    assert cloud.calls() == []  # never routed to codex


def test_branch_flag_is_cloud_only(cloud, capsys):
    code = cli.main(["run", "--engine", "codex", "--cwd", str(cloud.repo), "--task", "x", "--branch", "b"])
    assert code == 2
    assert "--branch is only for --where cloud" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# status parsing / status / wait / result
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("text", "status", "raw"),
    [
        ("Task status: pending\n", "running", "pending"),
        ("status: [READY]\nAdded the feature and tests.\n", "done", "READY"),
        ("Title: x\nStatus: Error\nenvironment setup failed\n", "failed", "Error"),
        ('{"status": "completed", "message": "all good"}', "done", "completed"),
        ("[in progress] working on it\n", "running", "in progress"),
        ("cancelled by user\n", "interrupted", "cancelled"),
        # The title after the leading token is free text, never a status.
        ("[READY] Fix error handling\n", "done", "READY"),
        ("[READY] Add cancellation support\n", "done", "READY"),
        ("[PENDING] Fix failing tests\n", "running", "PENDING"),
        ("something we do not understand\n", "running", ""),
        ("Title: x\nfixed the error path\n", "running", ""),
    ],
)
def test_parse_status(text, status, raw):
    parsed = _cloud.parse_status(text)
    assert parsed.status == status
    assert parsed.raw_status == raw


def test_parse_status_keeps_message():
    parsed = _cloud.parse_status("status: ready\nAdded the feature and tests.\n")
    assert parsed.message == "Added the feature and tests."


def test_summarize_diff():
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n-x\n+y\n+z\n"
        "diff --git a/old.py b/new.py\n+q\n"
    )
    summary = _cloud.summarize_diff(diff)
    assert summary.files == ["a.py", "old.py", "new.py"] and summary.added == 3 and summary.removed == 1
    assert "3 file(s) changed, +3 -1" in summary.text()


def _submit(cloud, capsys) -> str:
    assert _run_cloud(cloud, "--json") == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])["job_id"]


def test_status_polls_codex_cloud_status(cloud, capsys):
    job_id = _submit(cloud, capsys)
    assert cli.main(["status", job_id, "--db", str(cloud.db)]) == 0
    out = capsys.readouterr().out
    assert "where=cloud" in out and "running" in out and "cloud status: pending" in out
    assert cloud.calls()[-1]["argv"] == ["cloud", "status", TASK_URL]

    cloud.set_status("status: ready\nDone: feature added.\n")
    assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
    job = json.loads(capsys.readouterr().out)
    assert job["status"] == "done" and job["cloud_status"] == "ready"


def test_status_poll_error_keeps_job_running(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    monkeypatch.setenv("FAKE_CODEX_FAIL", "status")
    assert cli.main(["status", job_id, "--db", str(cloud.db)]) == 0
    captured = capsys.readouterr()
    assert "running" in captured.out
    assert "last poll failed" in captured.err


def test_wait_and_result_show_message_and_diff(cloud, capsys):
    job_id = _submit(cloud, capsys)
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--timeout", "0.2", "--interval", "0.05"]) == 3
    assert "still running" in capsys.readouterr().err

    cloud.set_status("status: ready\nAdded the feature and tests.\n")
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--interval", "0.05"]) == 0
    out = capsys.readouterr().out
    assert "[done] cloud job" in out
    assert "Added the feature and tests." in out
    assert "diff: 1 file(s) changed, +1 -0" in out and "cloud_change.txt" in out
    assert ["cloud", "diff", TASK_URL] in [c["argv"] for c in cloud.calls()]


def test_result_exit_code_for_failed_cloud_task(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: error\nsetup script failed\n")
    assert cli.main(["result", job_id, "--db", str(cloud.db)]) == 1
    out = capsys.readouterr().out
    assert "[failed]" in out and "setup script failed" in out


def test_cancel_cloud_job_stops_provider_and_frees_place(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    calls = []
    monkeypatch.setattr(
        _cloud_stop,
        "stop",
        lambda provider, handle: calls.append((provider, handle)) or {
            "provider": provider, "handle": handle, "status": "stopped"
        },
    )
    assert cli.main(["cancel", job_id, "--db", str(cloud.db)]) == 0
    out = capsys.readouterr().out
    assert calls == [("codex", "task_e_abc123")]
    assert "codex task_e_abc123: stopped" in out
    assert "[interrupted]" in out and "local tracking is interrupted" in out
    assert _cloud.active_jobs(_store.build_store(cloud.db)) == []


def test_cancel_cloud_job_failure_is_nonzero_and_keeps_tracking(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    monkeypatch.setattr(_cloud_stop, "stop", lambda *args: (_ for _ in ()).throw(RuntimeError("provider refused")))

    assert cli.main(["cancel", job_id, "--db", str(cloud.db)]) == 1

    output = capsys.readouterr()
    assert "codex task_e_abc123: failed: provider refused" in output.out
    assert f"job {job_id} remains running locally" in output.err
    assert [job["job_id"] for job in _cloud.active_jobs(_store.build_store(cloud.db))] == [job_id]


def test_final_cancel_cloud_job_records_intent(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    monkeypatch.setattr(_cloud_stop, "stop", lambda *_: {"status": "stopped"})
    assert cli.main(["cancel", job_id, "--final", "--reason", "merged", "--db", str(cloud.db)]) == 0
    store = _store.build_store(cloud.db)
    job = _jobs.find_job(store, _store.build_job_registry(store), job_id)
    assert job["status"] == "interrupted"
    assert job["cancel_final"] is True and job["cancel_reason"] == "merged"


# --------------------------------------------------------------------------- #
# concurrency
# --------------------------------------------------------------------------- #


def test_cloud_jobs_ignore_local_engine_slots(cloud, capsys):
    # Local codex limit is 1 and a (live) local job holds it...
    slot = EngineSlot("codex", 1, _concurrency.load_config().slot_dir)
    slot.try_acquire("local-job")
    try:
        assert _concurrency.engine_at_limit("codex")  # ...so a local codex job would be refused,
        assert _run_cloud(cloud) == 0  # but a cloud job is not.
        capsys.readouterr()
        # And a cloud job takes no local slot: nothing new in the slot directory.
        slots = sorted(p.name for p in _concurrency.load_config().slot_dir.glob("*.slot"))
        assert slots == ["codex-local-job.slot"]
    finally:
        slot.release()


def test_cloud_limit_is_separate_and_configurable(cloud, capsys):
    _set_cloud_config("\n[cloud]\nconcurrency = 1\n")
    assert _run_cloud(cloud) == 0
    capsys.readouterr()
    assert _run_cloud(cloud) == 2
    err = capsys.readouterr().err
    assert "cloud jobs are at their concurrency limit (1)" in err
    # The refused submit never reached codex cloud exec (status polls only).
    assert [c["argv"][1] for c in cloud.calls()].count("exec") == 1
    # Local codex slots are untouched by cloud jobs.
    assert _concurrency.engine_at_limit("codex") == []


def test_finished_cloud_task_frees_its_place_on_next_submit(cloud, capsys):
    _set_cloud_config("\n[cloud]\nconcurrency = 1\n")
    assert _run_cloud(cloud) == 0
    capsys.readouterr()
    cloud.set_status("status: ready\nok\n")
    assert _run_cloud(cloud) == 0  # the refresh before refusing saw the first task finish
    store = _store.build_store(cloud.db)
    assert len(_cloud.active_jobs(store)) == 1


def test_default_cloud_limit_admits_four(cloud, capsys):
    for _ in range(4):
        assert _run_cloud(cloud) == 0
    assert _run_cloud(cloud) == 2
    assert "concurrency limit (4)" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# apply
# --------------------------------------------------------------------------- #


def test_apply_runs_in_a_separate_worktree_and_does_not_push(cloud, capsys):
    job_id = _submit(cloud, capsys)
    assert cli.main(["apply", job_id, "--db", str(cloud.db)]) == 1
    assert "not done" in capsys.readouterr().err

    cloud.set_status("status: ready\nok\n")
    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    worktree = Path(outcome["worktree"])
    assert outcome["pushed"] is False
    assert outcome["branch"] == f"cloud/{job_id[:8]}"
    assert worktree != cloud.repo and cloud.repo not in worktree.parents

    # codex cloud apply ran inside the new worktree...
    apply_call = [c for c in cloud.calls() if c["argv"][1] == "apply"][-1]
    assert apply_call["argv"] == ["cloud", "apply", TASK_URL]
    assert Path(apply_call["cwd"]).resolve() == worktree.resolve()
    assert (worktree / "cloud_change.txt").is_file()
    # ...and the user's checkout is untouched, still on its own branch.
    assert not (cloud.repo / "cloud_change.txt").exists()
    assert _git(cloud.repo, "status", "--porcelain") == ""
    assert _git(cloud.repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == outcome["branch"]
    assert any("cloud_change.txt" in line for line in outcome["changed"])

    # A second apply is refused rather than clobbering the first worktree.
    assert cli.main(["apply", job_id, "--db", str(cloud.db)]) == 1
    assert "already applied" in capsys.readouterr().err


def test_apply_retry_recovers_clean_worktree_created_before_owner_marker(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nok\n")
    store = _store.build_store(cloud.db)
    job = _jobs.find_job(store, _store.build_job_registry(store), job_id)
    branch = f"cloud/{job_id[:8]}"
    worktree = _cloud.worktrees_dir(cloud.db) / job_id
    worktree.parent.mkdir(parents=True)
    # This is the exact state left if the process dies after `worktree add`
    # and before its ownership marker is recorded.
    _git(cloud.repo, "worktree", "add", "-b", branch, str(worktree), job["base_commit"])

    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert Path(outcome["worktree"]) == worktree
    assert (worktree / "cloud_change.txt").is_file()


def test_clean_unmarked_worktree_with_operator_commit_is_kept(cloud):
    job_id = "deadbeef"
    branch = f"cloud/{job_id}"
    worktree = _cloud.worktrees_dir(cloud.db) / job_id
    worktree.parent.mkdir(parents=True)
    base = _git(cloud.repo, "rev-parse", "HEAD")
    _git(cloud.repo, "worktree", "add", "-b", branch, str(worktree), base)
    (worktree / "operator.txt").write_text("keep me\n", encoding="utf-8")
    _git(worktree, "add", "operator.txt")
    _git(worktree, "commit", "-qm", "Operator work")

    manual = _cloud._git_at_command(cloud.repo, f"worktree remove {shlex.quote(str(worktree))}")
    expected = f"branch {branch} contains commits beyond.*" + re.escape(manual)
    with pytest.raises(_cloud.CloudError, match=expected):
        _cloud._remove_clean_unmarked_worktree(cloud.repo, worktree, branch, job_id, base)

    assert worktree.is_dir()
    assert _git(worktree, "show", "--format=", "--name-only", "HEAD") == "operator.txt"
    assert _git(cloud.repo, "rev-parse", branch)


@pytest.mark.parametrize("untracked_config", ["normal", "no"])
def test_clean_unmarked_worktree_with_ignored_operator_file_is_kept(cloud, untracked_config):
    job_id = "deadbeef"
    branch = f"cloud/{job_id}"
    worktree = _cloud.worktrees_dir(cloud.db) / job_id
    worktree.parent.mkdir(parents=True)
    base = _git(cloud.repo, "rev-parse", "HEAD")
    _git(cloud.repo, "config", "status.showUntrackedFiles", untracked_config)
    (cloud.repo / ".git" / "info" / "exclude").write_text("operator.secret\n", encoding="utf-8")
    _git(cloud.repo, "worktree", "add", "-b", branch, str(worktree), base)
    (worktree / "operator.secret").write_text("keep me\n", encoding="utf-8")

    manual = _cloud._git_at_command(cloud.repo, f"worktree remove {shlex.quote(str(worktree))}")
    expected = r"ignored files.*operator\.secret.*" + re.escape(manual)
    with pytest.raises(_cloud.CloudError, match=expected):
        _cloud._remove_clean_unmarked_worktree(cloud.repo, worktree, branch, job_id, base)

    assert (worktree / "operator.secret").read_text(encoding="utf-8") == "keep me\n"
    assert _git(cloud.repo, "rev-parse", branch) == base


def test_branch_apply_marker_failure_removes_only_new_clean_worktree(cloud):
    job_id = "deadbeef"
    branch = f"cloud/{job_id}"
    worktree = _cloud.worktrees_dir(cloud.db) / job_id
    base = _git(cloud.repo, "rev-parse", "HEAD")

    class Provider:
        def apply_job(self, _store_arg, _registry, _job, **_kwargs):
            worktree.parent.mkdir(parents=True)
            _git(cloud.repo, "worktree", "add", "-b", branch, str(worktree), base)
            git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
            (git_dir / _cloud.APPLY_OWNER_FILE).mkdir()
            return {"base": base, "source_branch": "claude/result", "output": ""}

    job = {"job_id": job_id, "status": "done", "branch": "main"}
    with pytest.raises(_cloud.CloudError, match="could not record ownership"):
        _cloud._apply_from_branch(None, None, Provider(), job, root=cloud.repo,
                                  worktree=worktree, branch=branch, source=None)

    assert not worktree.exists()
    assert _git(cloud.repo, "branch", "--list", branch) == ""


def test_branch_apply_marker_failure_keeps_worktree_with_ignored_file(cloud):
    job_id = "deadbeef"
    branch = f"cloud/{job_id}"
    worktree = _cloud.worktrees_dir(cloud.db) / job_id
    (cloud.repo / ".gitignore").write_text("hook-output.txt\n", encoding="utf-8")
    _git(cloud.repo, "add", ".gitignore")
    _git(cloud.repo, "commit", "-qm", "Ignore checkout hook output")
    base = _git(cloud.repo, "rev-parse", "HEAD")

    class Provider:
        def apply_job(self, _store_arg, _registry, _job, **_kwargs):
            worktree.parent.mkdir(parents=True)
            _git(cloud.repo, "worktree", "add", "-b", branch, str(worktree), base)
            (worktree / "hook-output.txt").write_text("keep me\n", encoding="utf-8")
            git_dir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
            (git_dir / _cloud.APPLY_OWNER_FILE).mkdir()
            return {"base": base, "source_branch": "claude/result", "output": ""}

    manual = _cloud._git_at_command(cloud.repo, f"worktree remove {shlex.quote(str(worktree))}")
    job = {"job_id": job_id, "status": "done", "branch": "main"}
    store = _store.build_store(cloud.db)
    with pytest.raises(_cloud.CloudError, match=re.escape(manual)):
        _cloud._apply_from_branch(store, _store.build_job_registry(store), Provider(), job, root=cloud.repo,
                                  worktree=worktree, branch=branch, source=None)

    assert (worktree / "hook-output.txt").read_text(encoding="utf-8") == "keep me\n"
    assert _git(cloud.repo, "rev-parse", branch) == base


def test_worktree_listing_clearly_refuses_git_older_than_2_36(cloud, tmp_path, monkeypatch):
    tools = tmp_path / "tools"
    write_native_python_executable(
        tools,
        "git",
        """import sys
if sys.argv[-1] == "--version":
    print("git version 2.35.9")
    raise SystemExit(0)
print("unknown option: -z", file=sys.stderr)
raise SystemExit(129)
""",
    )
    monkeypatch.setenv("PATH", os.pathsep.join((str(tools), os.environ["PATH"])))
    _cloud._git_version.cache_clear()
    try:
        with pytest.raises(_cloud.CloudError, match=r"Git 2\.36 or newer.*2\.35\.9"):
            _cloud._worktree_records(cloud.repo)
    finally:
        _cloud._git_version.cache_clear()


def test_fake_exec_rejects_unknown_options(cloud):
    with pytest.raises(_cloud.CloudError):
        _cloud.CodexCloud()._run("exec", "--repo", "acme/widgets", cwd=cloud.repo, input="test")


def test_cloud_reads_use_bridge_cwd_even_from_repo(cloud, monkeypatch):
    monkeypatch.chdir(cloud.repo)
    monkeypatch.setenv("FAKE_CODEX_ERROR_LOG", "1")
    provider = _cloud.CodexCloud()

    assert _cloud_stop.codex_running() == []
    provider.status(TASK_URL)
    provider.diff(TASK_URL)

    assert [call["argv"][1] for call in cloud.calls()] == ["list", "status", "diff"]
    cli_dir = provider._cli_dir()
    assert {Path(call["cwd"]).resolve() for call in cloud.calls()} == {cli_dir.resolve()}
    assert not (cloud.repo / "error.log").exists()
    assert not (cli_dir / "error.log").exists()
    assert len(list(cli_dir.glob("*-error-*.log"))) == 3


@pytest.mark.parametrize("fail", [False, True])
def test_exec_moves_codex_error_log_out_of_repo(cloud, monkeypatch, fail):
    monkeypatch.setenv("FAKE_CODEX_ERROR_LOG", "1")
    if fail:
        monkeypatch.setenv("FAKE_CODEX_FAIL", "exec")
    provider = _cloud.CodexCloud()
    if fail:
        with pytest.raises(_cloud.CloudError):
            provider.submit(repo_dir=cloud.repo, env_id="env_widgets", branch="main", prompt="test")
    else:
        provider.submit(repo_dir=cloud.repo, env_id="env_widgets", branch="main", prompt="test")
    assert Path(cloud.calls()[0]["cwd"]).resolve() == cloud.repo.resolve()
    assert not (cloud.repo / "error.log").exists()
    assert len(list(provider._cli_dir().glob("exec-error-*.log"))) == 1


@pytest.mark.parametrize("tracked", [False, True])
def test_exec_leaves_an_unchanged_error_log_alone(cloud, tracked):
    log = cloud.repo / "error.log"
    log.write_text("user log\n", encoding="utf-8")
    if tracked:
        _git(cloud.repo, "add", "-f", "error.log")
        _git(cloud.repo, "commit", "-qm", "Add a user log")
    mtime = log.stat().st_mtime_ns
    provider = _cloud.CodexCloud()

    provider.submit(repo_dir=cloud.repo, env_id="env_widgets", branch="main", prompt="test")

    assert log.read_text(encoding="utf-8") == "user log\n"
    assert log.stat().st_mtime_ns == mtime
    assert not list(provider._cli_dir().glob("exec-error-*.log"))


def test_exec_moves_a_changed_error_log(cloud, monkeypatch):
    log = cloud.repo / "error.log"
    log.write_text("old log\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_CODEX_ERROR_LOG", "1")
    provider = _cloud.CodexCloud()

    provider.submit(repo_dir=cloud.repo, env_id="env_widgets", branch="main", prompt="test")

    assert not log.exists()
    assert len(list(provider._cli_dir().glob("exec-error-*.log"))) == 1


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.parametrize("locked", [False, True])
def test_exec_preserves_outcome_when_log_cleanup_fails(cloud, monkeypatch, capsys, fail, locked):
    monkeypatch.setenv("FAKE_CODEX_ERROR_LOG", "1")
    if fail:
        monkeypatch.setenv("FAKE_CODEX_FAIL", "exec")
    log = cloud.repo / "error.log"
    unlink = Path.unlink

    def fail_replace(self, target):
        assert self == log
        raise PermissionError("replace failed")

    def maybe_unlink(self, *args, **kwargs):
        if self == log and locked:
            raise PermissionError("unlink failed")
        return unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", maybe_unlink)
    provider = _cloud.CodexCloud()
    params = {"repo_dir": cloud.repo, "env_id": "env_widgets", "branch": "main", "prompt": "test"}
    if fail:
        with pytest.raises(_cloud.CloudError, match="exited 1: boom: exec"):
            provider.submit(**params)
    else:
        assert provider.submit(**params).handle == TASK_URL

    assert log.exists() == locked
    captured = capsys.readouterr()
    assert "acct-secret" not in captured.out + captured.err


def test_cloud_cli_directory_failure_is_a_cloud_error(cloud):
    results = _concurrency.config_path().parent / "results"
    results.write_text("blocks directory creation", encoding="utf-8")

    with pytest.raises(_cloud.CloudError, match="could not create the Codex Cloud CLI directory"):
        _cloud.CodexCloud().submit(repo_dir=cloud.repo, env_id="env_widgets", branch="main", prompt="test")

    assert cloud.calls() == []


def test_timed_out_exec_moves_log_and_prunes_old_logs(cloud, monkeypatch):
    provider = _cloud.CodexCloud()
    cli_dir = provider._cli_dir()
    old = cli_dir / "diff-error-123-1.log"
    recent = cli_dir / "status-error-123-2.log"
    unrelated = cli_dir / "unrelated-error-report.log"
    for path in (old, recent, unrelated):
        path.touch()
    stale = time.time() - 8 * 24 * 60 * 60
    for path in (old, unrelated):
        os.utime(path, (stale, stale))

    def time_out(argv, *, cwd, timeout, **_kwargs):
        (Path(cwd) / "error.log").write_text("account_id=acct-secret\n", encoding="utf-8")
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(_cloud.subprocess, "run", time_out)
    with pytest.raises(_cloud.CloudError, match="codex cloud exec timed out"):
        provider.submit(repo_dir=cloud.repo, env_id="env_widgets", branch="main", prompt="test")

    assert not (cloud.repo / "error.log").exists()
    assert len(list(cli_dir.glob("exec-error-*.log"))) == 1
    assert not old.exists()
    assert recent.exists()
    assert unrelated.exists()


def test_apply_moves_codex_error_log_out_of_worktree(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nok\n")
    monkeypatch.setenv("FAKE_CODEX_ERROR_LOG", "1")

    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    worktree = Path(outcome["worktree"])
    assert not (worktree / "error.log").exists()
    assert not (cloud.repo / "error.log").exists()
    moved = list((_concurrency.config_path().parent / "results" / "codex-cloud").glob("apply-error-*.log"))
    assert len(moved) == 1


def test_apply_keeps_a_tracked_error_log_in_the_worktree(cloud, capsys):
    (cloud.repo / "error.log").write_text("user log\n", encoding="utf-8")
    _git(cloud.repo, "add", "-f", "error.log")
    _git(cloud.repo, "commit", "-qm", "Add a user log")
    _git(cloud.repo, "push", "-q", "origin", "main")
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nok\n")

    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--json"]) == 0

    outcome = json.loads(capsys.readouterr().out)
    assert (Path(outcome["worktree"]) / "error.log").read_text(encoding="utf-8") == "user log\n"


def test_apply_refuses_local_jobs(cloud, capsys):
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    registry.write("localjob1", "x", tool_name="codex", status="done")
    _store.write_meta(store, "localjob1", {"job_id": "localjob1", "engine": "codex", "cwd": str(cloud.repo)})
    assert cli.main(["apply", "localjob1", "--db", str(cloud.db)]) == 2
    assert "local job" in capsys.readouterr().err


def test_stale_poll_does_not_overwrite_cancellation(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    real_status = _cloud.CodexCloud.status
    monkeypatch.setattr(
        _cloud_stop,
        "stop",
        lambda provider, handle: {"provider": provider, "handle": handle, "status": "stopped"},
    )

    def status_then_cancelled_meanwhile(self, handle):
        answer = real_status(self, handle)  # the provider says "pending"...
        assert cli.main(["cancel", job_id, "--db", str(cloud.db)]) == 0  # ...while another process cancels
        return answer

    monkeypatch.setattr(_cloud.CodexCloud, "status", status_then_cancelled_meanwhile)
    assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
    job = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert job["status"] == "interrupted"
    assert job["cloud_status"] == "pending"  # the poll's metadata is still kept
    assert _cloud.active_jobs(_store.build_store(cloud.db)) == []  # no place resurrected


def test_cancel_during_submit_keeps_interrupted_and_records_handle(cloud, monkeypatch, capsys):
    real_submit = _cloud.CodexCloud.submit

    def submit_then_cancelled_meanwhile(self, **kwargs):
        sub = real_submit(self, **kwargs)
        store = _store.build_store(cloud.db)
        (record,) = _store.all_job_records(store)
        _cloud.mark_interrupted(store, _store.build_job_registry(store), record["job_id"], "cancelled")
        return sub

    monkeypatch.setattr(_cloud.CodexCloud, "submit", submit_then_cancelled_meanwhile)
    assert _run_cloud(cloud, "--json") == 0
    job = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert job["status"] == "interrupted" and job["cloud_handle"] == TASK_URL


def test_failed_apply_cleans_untouched_worktree_and_is_retryable(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nok\n")
    monkeypatch.setenv("FAKE_CODEX_FAIL", "apply")
    assert cli.main(["apply", job_id, "--db", str(cloud.db)]) == 1
    assert "codex cloud apply exited 1" in capsys.readouterr().err
    branch = f"cloud/{job_id[:8]}"
    assert _git(cloud.repo, "branch", "--list", branch) == ""
    assert not (_cloud.worktrees_dir(cloud.db) / job_id).exists()

    monkeypatch.delenv("FAKE_CODEX_FAIL")
    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert (Path(outcome["worktree"]) / "cloud_change.txt").is_file()


def test_failed_apply_keeps_partial_changes(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nok\n")
    monkeypatch.setenv("FAKE_CODEX_PARTIAL", "1")
    assert cli.main(["apply", job_id, "--db", str(cloud.db)]) == 1
    err = capsys.readouterr().err
    worktree = _cloud.worktrees_dir(cloud.db) / job_id
    assert "partial changes kept in" in err
    assert (worktree / "half_applied.txt").is_file()  # never deleted blindly
    store = _store.build_store(cloud.db)
    job = _jobs.find_job(store, _store.build_job_registry(store), job_id)
    assert job["apply_failed_worktree"] == str(worktree.resolve()) and "applied_worktree" not in job


def test_status_nonzero_exit_with_error_status_marks_failed(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: error\nsetup script failed\n")  # the fake exits 1 for this, like the CLI
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--interval", "0.05"]) == 1
    out = capsys.readouterr().out
    assert "[failed]" in out and "setup script failed" in out


def test_wait_keeps_job_running_after_persistent_poll_failures(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    monkeypatch.setenv("FAKE_CODEX_FAIL", "status")  # exit 1 with no status in the output
    code = cli.main(["wait", job_id, "--db", str(cloud.db), "--timeout", "0.05", "--interval", "0.005"])
    assert code == 4
    assert "still unknown" in capsys.readouterr().err
    store = _store.build_store(cloud.db)
    job = _jobs.find_job(store, _store.build_job_registry(store), job_id)
    assert job["status"] == "running" and _cloud.active_jobs(store)


def test_wait_caps_backoff_exponent_after_many_poll_failures(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    meta = _store.read_meta(store, job_id) or {}
    meta["poll_errors_in_a_row"] = 1025
    _store.write_meta(store, job_id, meta)
    cloud.set_status("status: ready\nRecovered result.\n")
    monkeypatch.setattr(_cloud.random, "uniform", lambda _a, _b: 0.0)
    monkeypatch.setattr(_cloud.time, "sleep", lambda _delay: None)

    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--interval", "0.01"]) == 0
    assert "Recovered result." in capsys.readouterr().out


def test_poll_clock_spaces_first_poll_from_separate_waiters(cloud, monkeypatch):
    stores = [_store.build_store(cloud.db), _store.build_store(cloud.db)]
    now = [100.0]
    sleeps = []
    monkeypatch.setattr(_cloud.time, "time", lambda: now[0])

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(_cloud.time, "sleep", sleep)
    for store in stores:
        assert _cloud._wait_for_poll_turn(store, "codex", 5.0, 0.0, None)

    assert sleeps == [5.0]


def test_poll_clock_is_scoped_to_task(cloud, monkeypatch):
    store = _store.build_store(cloud.db)
    now = [100.0]
    sleeps = []
    monkeypatch.setattr(_cloud.time, "time", lambda: now[0])

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(_cloud.time, "sleep", sleep)

    assert _cloud._wait_for_poll_turn(store, "task-a", 5.0, 0.0, None)
    assert _cloud._wait_for_poll_turn(store, "task-b", 5.0, 0.0, None)

    assert sleeps == []


def test_short_waiters_do_not_advance_poll_clock(cloud, monkeypatch):
    store = _store.build_store(cloud.db)
    key = f"{_cloud.POLL_CLOCK_PREFIX}task-id"
    now = [100.0]
    store.write(key, now[0])
    monkeypatch.setattr(_cloud.time, "time", lambda: now[0])
    monkeypatch.setattr(_cloud.time, "monotonic", lambda: now[0])

    def sleep(delay):
        now[0] += delay

    monkeypatch.setattr(_cloud.time, "sleep", sleep)
    for _ in range(3):
        deadline = _cloud.time.monotonic() + 1.0
        assert not _cloud._wait_for_poll_turn(store, "task-id", 5.0, 0.0, deadline)

    assert now[0] == 103.0
    assert store.read(key) == 100.0


def test_wait_deadline_does_not_poll_before_reserved_turn(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    store.write(f"{_cloud.POLL_CLOCK_PREFIX}{job_id}", _cloud.time.time() + 120.0)
    sleeps = []
    monkeypatch.setattr(_cloud.random, "uniform", lambda _a, _b: 0.0)
    monkeypatch.setattr(_cloud.time, "sleep", sleeps.append)

    def unexpected_refresh(*_args, **_kwargs):
        pytest.fail("refresh issued a provider poll before the reserved turn")

    monkeypatch.setattr(_cloud, "refresh", unexpected_refresh)
    result = _cloud.wait_job(lambda: _store.build_store(cloud.db), job_id, timeout=1.0, interval=5.0)

    assert result is not None and result["status"] == "running"
    assert len(sleeps) == 1 and 0.0 < sleeps[0] <= 1.0


def test_resumed_waiter_subtracts_elapsed_time_from_retry_after(cloud, monkeypatch, capsys):
    # A Retry-After stored 200 s ago has already expired: a short resumed wait
    # must poll again instead of rescheduling the full 120 s from now.
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    meta = _store.read_meta(store, job_id) or {}
    meta.update(poll_errors_in_a_row=1, last_poll_error="HTTP 429 Too Many Requests; Retry-After: 120",
                last_polled_at=_cloud.time.time() - 200.0)
    _store.write_meta(store, job_id, meta)
    monkeypatch.setattr(_cloud.random, "uniform", lambda _a, _b: 0.0)
    monkeypatch.setattr(_cloud.time, "sleep", lambda _s: None)
    polled = []
    real_refresh = _cloud.refresh

    def counting_refresh(*args, **kwargs):
        polled.append(True)
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(_cloud, "refresh", counting_refresh)
    _cloud.wait_job(lambda: _store.build_store(cloud.db), job_id, timeout=1.0, interval=0.01)
    assert polled, "the resumed waiter never polled although Retry-After had expired"


def test_wait_any_uses_shared_retry_after_gate(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    meta = _store.read_meta(store, job_id) or {}
    meta.update(poll_errors_in_a_row=1, last_poll_error="HTTP 429 Too Many Requests; Retry-After: 120",
                last_polled_at=_cloud.time.time())
    _store.write_meta(store, job_id, meta)
    before = len([call for call in cloud.calls() if call["argv"][1] == "status"])

    assert cli.main(["wait-any", job_id, "--db", str(cloud.db), "--timeout", "0.01",
                     "--interval", "0.001"]) == 3
    after = len([call for call in cloud.calls() if call["argv"][1] == "status"])
    assert after == before


def test_wait_any_zero_timeout_still_polls_cloud_once(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nCompleted during the check.\n")
    before = len([call for call in cloud.calls() if call["argv"][1] == "status"])

    assert cli.main(["wait-any", job_id, "--db", str(cloud.db), "--timeout", "0"]) == 0

    payload = json.loads(capsys.readouterr().out)
    after = len([call for call in cloud.calls() if call["argv"][1] == "status"])
    assert payload["event"] == "done"
    assert after == before + 1


def test_wait_any_backoff_job_does_not_block_ready_job(cloud, capsys):
    backed_off = _submit(cloud, capsys)
    ready = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    meta = _store.read_meta(store, backed_off) or {}
    meta.update(poll_errors_in_a_row=1, last_poll_error="HTTP 429; Retry-After: 60",
                last_polled_at=_cloud.time.time())
    _store.write_meta(store, backed_off, meta)
    cloud.set_status("status: ready\nThe other job is complete.\n")

    assert cli.main(["wait-any", backed_off, ready, "--db", str(cloud.db), "--timeout", "0"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["job_id"] == ready
    assert payload["event"] == "done"


def test_waiter_consumes_poll_completed_during_its_reserved_wait(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    job = _cloud._merged(store, registry, job_id)
    provider_calls = 0
    real_refresh = _cloud.refresh

    def counting_refresh(*args, **kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return real_refresh(*args, **kwargs)

    def another_waiter_polls(*_args, **_kwargs):
        counting_refresh(store, registry, job)
        return True

    monkeypatch.setattr(_cloud, "refresh", counting_refresh)
    monkeypatch.setattr(_cloud, "_wait_for_poll_turn", another_waiter_polls)
    latest, got_turn = _cloud.poll_job_once(store, registry, job, interval=1.0, deadline=None)

    assert got_turn and latest["status"] == "running"
    assert provider_calls == 1


def test_consecutive_poll_errors_grow_exponential_backoff(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    delays = []
    now = 100.0
    monkeypatch.setattr(_cloud, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(_cloud.random, "uniform", lambda _a, _b: 0.0)
    monkeypatch.setattr(_cloud, "_wait_for_poll_turn",
                        lambda _store, _task, _interval, delay, _deadline: delays.append(delay) or False)
    for errors in (1, 2, 3):
        meta = _store.read_meta(store, job_id) or {}
        meta.update(poll_errors_in_a_row=errors, last_poll_error="HTTP 503 Service Unavailable",
                    last_polled_at=now)
        _store.write_meta(store, job_id, meta)
        _cloud.poll_job_once(store, registry, _cloud._merged(store, registry, job_id), interval=2.0,
                             deadline=None)

    assert delays == [2.0, 4.0, 8.0]


def test_unparseable_status_output_never_fails_job(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("something we do not understand\n")  # exit 0, but names no status
    for _ in range(8):
        assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "running"
    assert cli.main(["result", job_id, "--db", str(cloud.db)]) == 0
    out = capsys.readouterr().out
    assert "[running]" in out and "no recognisable status" not in out


def test_429_then_completed_retries_and_honours_retry_after(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    answers = iter([_cloud.CloudError("HTTP 429 Too Many Requests; Retry-After: 2"),
                    _cloud.CloudStatus("done", "completed", "finished", "status: completed")])
    now = 100.0
    poll_times = []

    def read_clock():
        return now

    def sleep(delay):
        nonlocal now
        now += delay

    def status(_self, _handle):
        poll_times.append(now)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(_cloud.CodexCloud, "status", status)
    monkeypatch.setattr(_cloud.random, "uniform", lambda _a, _b: 0.0)
    monkeypatch.setattr(_cloud, "time", SimpleNamespace(time=read_clock, monotonic=read_clock, sleep=sleep))
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--timeout", "5", "--interval", "0.01"]) == 0
    assert poll_times == [100.0, 102.0]
    job = _jobs.find_job(_store.build_store(cloud.db), _store.build_job_registry(_store.build_store(cloud.db)), job_id)
    assert job["status"] == "done"


def test_transient_status_failures_retry_until_success(cloud, monkeypatch, capsys):
    """Rate limits, server errors, and transport timeouts are observations, not task failures."""
    job_id = _submit(cloud, capsys)
    answers = iter([
        _cloud.CloudError("HTTP 429 Rate limit exceeded; Retry-After: 0.05"),
        _cloud.CloudError("HTTP 503 Service Unavailable"),
        subprocess.TimeoutExpired("codex cloud status", 1),
        _cloud.CloudStatus("done", "completed", "finished", "status: completed"),
    ])
    observed_before_poll = []
    poll_times = []
    now = 100.0

    def read_clock():
        return now

    def sleep(delay):
        nonlocal now
        now += delay

    def status(_self, _handle):
        poll_times.append(read_clock())
        current_store = _store.build_store(cloud.db)
        current = _jobs.find_job(current_store, _store.build_job_registry(current_store), job_id)
        observed_before_poll.append(current["status"])
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(_cloud.CodexCloud, "status", status)
    monkeypatch.setattr(_cloud.random, "uniform", lambda _a, _b: 0.0)
    monkeypatch.setattr(_cloud, "time", SimpleNamespace(time=read_clock, monotonic=read_clock, sleep=sleep))
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--timeout", "1", "--interval", "0.02"]) == 0
    store = _store.build_store(cloud.db)
    job = _jobs.find_job(store, _store.build_job_registry(store), job_id)
    assert job["status"] == "done"
    assert job["poll_errors_in_a_row"] == 0
    assert job["last_poll_error"] is None
    assert observed_before_poll == ["running"] * 4
    # Only sleep advances the clock, so each gap measures the requested wait.
    gaps = [later - earlier for earlier, later in pairwise(poll_times)]
    assert gaps == pytest.approx([0.05, 0.04, 0.08])  # Retry-After, then exponential backoff.


@pytest.mark.parametrize("http_status", ["429 Too Many Requests", "503 Service Unavailable"])
def test_status_text_transport_error_keeps_job_running(cloud, monkeypatch, capsys, http_status):
    job_id = _submit(cloud, capsys)
    message = f"Error: get_task_details failed: HTTP {http_status}"
    monkeypatch.setattr(_cloud.CodexCloud, "_run",
                        lambda _self, *_args, **_kwargs: (1, message, ""))

    assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
    job = json.loads(capsys.readouterr().out)
    assert job["status"] == "running"
    assert message in job["last_poll_error"]
    assert job["poll_errors_in_a_row"] == 1


def test_resync_recovers_legacy_poll_failed_job(cloud, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    meta = _store.read_meta(store, job_id) or {}
    meta.pop("last_poll_error", None)
    # This is the exact doubled-prefix shape produced by the old refresh path:
    # parse_status treated the first Error as a status and then refresh wrapped
    # the raw output because the parsed message was empty.
    _cloud._write(store, registry, job_id, meta, status="failed",
                  error="cloud task Error: Error: get_task_details failed: HTTP 429 Too Many Requests")
    cloud.set_status("status: ready\nRecovered result.\n")

    assert cli.main(["resync", job_id, "--db", str(cloud.db), "--json"]) == 0
    recovered = json.loads(capsys.readouterr().out)
    assert recovered["status"] == "done"
    assert recovered["job_log"][-1]["event"] == "resync"


@pytest.mark.parametrize("status", ["429 Too Many Requests", "503 Service Unavailable"])
def test_status_text_transport_error_accepts_status_without_http(cloud, monkeypatch, capsys, status):
    job_id = _submit(cloud, capsys)
    message = f"Error: get_task_details failed: unexpected status {status}"
    monkeypatch.setattr(_cloud.CodexCloud, "_run",
                        lambda _self, *_args, **_kwargs: (1, message, ""))

    assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
    job = json.loads(capsys.readouterr().out)
    assert job["status"] == "running"
    assert message in job["last_poll_error"]


def test_transport_failure_marker_does_not_cross_lines():
    assert not _cloud._is_transient_transport_error(
        "Error: get_task_details failed:\nThe task later timed out"
    )


def test_ready_status_wins_over_transport_shaped_message(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("[READY] Completed\nget_task_details failed: HTTP 503 in an example\n")

    assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"


def test_resync_restores_running_job_after_legacy_poll_failure(cloud, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    meta = _store.read_meta(store, job_id) or {}
    meta["last_poll_error"] = "temporary provider failure"
    _cloud._write(store, registry, job_id, meta, status="failed", error="cloud status: Error")
    cloud.set_status("Task status: pending\nStill working.\n")

    assert cli.main(["resync", job_id, "--db", str(cloud.db), "--json"]) == 4
    recovered = json.loads(capsys.readouterr().out)
    assert recovered["status"] == "running"
    assert recovered.get("error") is None
    assert recovered["last_poll_error"] is None
    assert recovered["job_log"][-1]["to"] == "running"


def test_bracketed_error_status_exits_nonzero_and_fails_job(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("[ERROR] Fix request timeout handling\nsetup script failed\n")  # exits 1 like upstream
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--interval", "0.01"]) == 1
    assert "[failed]" in capsys.readouterr().out


def test_bracketed_ready_title_with_http_error_wording_completes_wait_any(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("[READY] Fix HTTP 503 retries\nCompleted successfully\n")

    assert cli.main(["wait-any", job_id, "--db", str(cloud.db), "--timeout", "0"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["event"] == "done"


def test_identical_transport_errors_never_replace_the_running_job(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    message = "Error: get_task_details failed: HTTP 503 Service Unavailable"
    monkeypatch.setattr(_cloud.CodexCloud, "_run",
                        lambda _self, *_args, **_kwargs: (1, message, ""))

    for _attempt in range(1, 9):
        assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
        job = json.loads(capsys.readouterr().out)
        assert job["status"] == "running"
    assert job["poll_errors_in_a_row"] == 8


def test_identical_transport_errors_never_make_running_task_failed(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    message = "Error: get_task_details failed: HTTP 503 Service Unavailable"
    replies = iter([(1, message, "")] * 8 + [(0, "status: ready\nCompleted\n", "")])
    monkeypatch.setattr(_cloud.CodexCloud, "_run", lambda _self, *_args, **_kwargs: next(replies))
    now = time.time()
    monkeypatch.setattr(_cloud, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic))
    args = ["wait-any", job_id, "--db", str(cloud.db), "--timeout", "0"]

    for _ in range(8):
        now += _cloud.MAX_POLL_BACKOFF + 1
        assert cli.main(args) == 3
        assert not capsys.readouterr().out

    now += _cloud.MAX_POLL_BACKOFF + 1
    assert cli.main(args) == 0
    event = json.loads(capsys.readouterr().out)
    assert event["job_id"] == job_id
    assert event["event"] == "done"


def test_cloud_wait_has_a_default_timeout(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    monkeypatch.setattr(_cloud, "DEFAULT_CLOUD_WAIT_TIMEOUT", 0.1)
    assert cli.main(["wait", job_id, "--db", str(cloud.db), "--interval", "0.02"]) == 3
    assert "still running after 0s" in capsys.readouterr().err


@pytest.mark.parametrize(
    "bad", ["12345678/../../../../escape", "../x", "a b", "x" * 65, "fixedid1", "ABCDEF12", "1234567", "f" * 33]
)
def test_job_id_must_be_hex_or_uuid(cloud, bad, capsys):
    assert _run_cloud(cloud, "--job-id", bad) == 2
    assert "job id must be" in capsys.readouterr().err
    assert cloud.calls() == []
    assert not any(_cloud.worktrees_dir(cloud.db).parent.rglob("escape"))


@pytest.mark.parametrize("good", ["deadbeef", "0123456789abcdef0123456789abcdef", "12345678-9abc-4def-8123-456789abcdef"])
def test_job_id_accepts_hex_and_uuid(cloud, good, capsys):
    assert _run_cloud(cloud, "--job-id", good, "--json") == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["job_id"] == good


def test_apply_refuses_a_traversal_job_id_from_a_tampered_record(cloud, capsys):
    bad = "12345678/../../../../escape"
    store = _store.build_store(cloud.db)
    job = {"job_id": bad, "where": "cloud", "status": "done", "engine": "codex", "cloud_handle": TASK_URL,
           "cwd": str(cloud.repo), "repo_root": str(cloud.repo), "branch": "main"}
    with pytest.raises(_cloud.CloudError, match="not hex or a UUID"):
        _cloud.apply_job(store, _store.build_job_registry(store), job, db_path=cloud.db)
    assert not any(cloud.root.parent.rglob("escape"))
    assert [c for c in cloud.calls() if c["argv"][1] == "apply"] == []


def test_worktree_containment_uses_resolved_paths(tmp_path):
    container = tmp_path / "cloud-worktrees"
    container.mkdir()
    assert _cloud._inside(container / "deadbeef", container)
    assert not _cloud._inside(container / ".." / "escape", container)
    link = container / "link"
    try:
        link.symlink_to(tmp_path, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        # Locked-down Windows test accounts can still create directory junctions.
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(tmp_path)],
                       check=True, capture_output=True)
    assert not _cloud._inside(container / "link" / "escape", container)


def test_existing_job_id_is_not_overwritten(cloud, capsys):
    assert _run_cloud(cloud, "--job-id", "deadbeef") == 0
    capsys.readouterr()
    assert _run_cloud(cloud, "--job-id", "deadbeef") == 2
    assert "already exists" in capsys.readouterr().err
    assert [c["argv"][1] for c in cloud.calls()].count("exec") == 1


def test_bad_branch_name_is_refused(cloud, capsys):
    assert _run_cloud(cloud, "--branch", "bad..name") == 2
    assert "not a valid branch name" in capsys.readouterr().err
    assert cloud.calls() == []


def test_apply_refuses_moved_branch_unless_rebase(cloud, tmp_path, capsys):
    # A bare "origin" so the branch has a real remote tip to record and later move.
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(cloud.repo, "remote", "add", "real", str(origin))
    _git(cloud.repo, "push", "-q", "real", "main")
    _git(cloud.repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    _git(cloud.repo, "config", "remote.origin.url", origin.as_posix())  # fetchable; slug comes from the map below
    _set_cloud_config(f'"{_cloud.parse_remote(origin.as_posix())}" = "env_widgets"\n')
    base = _git(cloud.repo, "rev-parse", "HEAD")

    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    assert _jobs.find_job(store, _store.build_job_registry(store), job_id)["base_commit"] == base

    # The branch moves on the remote after the task started.
    (cloud.repo / "later.txt").write_text("later\n", encoding="utf-8")
    _git(cloud.repo, "add", "later.txt")
    _git(cloud.repo, "commit", "-q", "-m", "later")
    _git(cloud.repo, "push", "-q", "real", "main")
    _git(cloud.repo, "fetch", "-q", "origin")

    cloud.set_status("status: ready\nok\n")
    head = _git(cloud.repo, "rev-parse", "HEAD")
    assert cli.main(["apply", job_id, "--db", str(cloud.db)]) == 1
    err = capsys.readouterr().err
    assert f"has moved from {base[:12]}" in err and head[:12] in err and "--rebase" in err
    assert [c for c in cloud.calls() if c["argv"][1] == "apply"] == []  # nothing applied
    assert not (_cloud.worktrees_dir(cloud.db) / job_id).exists()

    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--rebase", "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome["base"] == head and outcome["rebased_from"] == base
    assert _git(Path(outcome["worktree"]), "rev-parse", "HEAD") == head


def test_apply_uses_recorded_base_when_branch_has_not_moved(cloud, tmp_path, capsys):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", str(origin))
    _git(cloud.repo, "push", "-q", str(origin), "main")
    _git(cloud.repo, "config", "remote.origin.url", origin.as_posix())
    _git(cloud.repo, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    _set_cloud_config(f'"{_cloud.parse_remote(origin.as_posix())}" = "env_widgets"\n')
    base = _git(cloud.repo, "rev-parse", "HEAD")
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nok\n")
    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--json"]) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome["base"] == base and outcome["rebased_from"] is None


def test_provider_diagnostics_are_redacted(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("oops\n")
    monkeypatch.setenv("FAKE_CODEX_FAIL", "status")
    real_run = _cloud.CodexCloud._run

    def leaky(self, *args, **kwargs):
        if args and args[0] == "status":
            return 1, "", "401: Authorization: Bearer abcdefghijklmnop0123 rejected (token=sk-live-0123456789abcdef)"
        return real_run(self, *args, **kwargs)

    monkeypatch.setattr(_cloud.CodexCloud, "_run", leaky)
    assert cli.main(["status", job_id, "--db", str(cloud.db)]) == 0
    err = capsys.readouterr().err
    assert "abcdefghijklmnop0123" not in err and "sk-live-0123456789abcdef" not in err
    assert "[redacted]" in err
    store = _store.build_store(cloud.db)
    stored = json.dumps(_jobs.find_job(store, _store.build_job_registry(store), job_id))
    assert "abcdefghijklmnop0123" not in stored and "sk-live" not in stored


def test_windows_batch_shim_is_never_executed(tmp_path, monkeypatch):
    shim_dir = tmp_path / "npm"
    shim_dir.mkdir()
    shim = shim_dir / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("CODEX_BIN", str(shim))
    with pytest.raises(_cloud.CloudError, match="batch shim"):
        _cloud._codex_argv()
    script = shim_dir / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    script.parent.mkdir(parents=True)
    script.write_text("", encoding="utf-8")
    (shim_dir / "node.exe").write_text("", encoding="utf-8")
    assert _cloud._codex_argv() == [str(shim_dir / "node.exe"), str(script)]


def test_brief_secrets_are_redacted_in_the_stored_record(cloud, capsys):
    token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    bearer = "Bearer " + "zyxwvutsrqponmlk9876"
    brief = f"Call the API with {bearer} and clone with {token}"
    code = cli.main(
        ["run", "--where", "cloud", "--engine", "codex", "--cwd", str(cloud.repo), "--root", str(cloud.root),
         "--task", brief, "--no-brief-check", "--db", str(cloud.db), "--allow-cloud", "--json"]
    )
    assert code == 0
    captured = capsys.readouterr()
    assert "credential-looking text" in captured.err
    job_id = json.loads(captured.out.strip().splitlines()[-1])["job_id"]
    store = _store.build_store(cloud.db)
    stored = json.dumps(_jobs.find_job(store, _store.build_job_registry(store), job_id))
    assert token not in stored and "zyxwvutsrqponmlk9876" not in stored and "[redacted]" in stored
    assert cli.main(["jobs", "--db", str(cloud.db)]) == 0
    listed = capsys.readouterr().out
    assert token not in listed and "zyxwvutsrqponmlk9876" not in listed


@pytest.mark.parametrize(
    "secret",
    ["Bearer abcdefghij0123456789", "sk-ant-api03-abcdefghijklmnop", "ghp_abcdefghijklmnopqrstuvwx",
     "github_pat_11ABCDEFG0123456789_abcdef", "AKIAABCDEFGHIJKLMNOP", "api_key=supersecretvalue"],
)
def test_redact_masks_common_credentials(secret):
    assert _cloud.redact(f"before {secret} after").startswith("before ")
    assert secret not in _cloud.redact(f"before {secret} after")


# --------------------------------------------------------------------------- #
# approval gate for cloud dispatch
# --------------------------------------------------------------------------- #


def test_cloud_requires_allow_cloud(cloud, capsys):
    code = cli.main(
        ["run", "--where", "cloud", "--engine", "codex", "--cwd", str(cloud.repo), "--root", str(cloud.root),
         "--task", "Add a feature", "--no-brief-check", "--db", str(cloud.db)]
    )
    assert code == 2
    assert "requires --allow-cloud" in capsys.readouterr().err
    assert cloud.calls() == []
    assert _store.all_job_records(_store.build_store(cloud.db)) == []


def test_allow_cloud_is_cloud_only(cloud, capsys):
    assert cli.main(["run", "--engine", "codex", "--cwd", str(cloud.repo), "--task", "x", "--allow-cloud"]) == 2
    assert "--allow-cloud is only for --where cloud" in capsys.readouterr().err


def test_cloud_brief_wording_is_not_scanned(cloud, capsys):
    code = cli.main(
        ["run", "--where", "cloud", "--engine", "codex", "--cwd", str(cloud.repo), "--root", str(cloud.root),
         "--task", "Fix the bug, push the branch, then delete the old branch", "--no-brief-check",
         "--db", str(cloud.db), "--allow-cloud", "--json"]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["job_id"]
    assert [call["argv"][1] for call in cloud.calls()] == ["exec"]


# --------------------------------------------------------------------------- #
# job id uniqueness is atomic with admission
# --------------------------------------------------------------------------- #


def test_concurrent_submits_with_the_same_job_id_admit_exactly_one(cloud, monkeypatch):
    import threading

    workers = 4
    barrier = threading.Barrier(workers, timeout=30)
    real_remote_base = _cloud._remote_base

    def remote_base_after_everyone_passed_the_fast_check(root, branch):
        barrier.wait()  # every thread is past the early existence check before any admits
        return real_remote_base(root, branch)

    monkeypatch.setattr(_cloud, "_remote_base", remote_base_after_everyone_passed_the_fast_check)
    outcomes: list[object] = []
    lock = threading.Lock()

    def submit() -> None:
        try:
            job = _cloud.submit_job(engine="codex", cwd=cloud.repo, task="Add a feature", db_path=cloud.db,
                                    job_id="cafebabe")
        except _cloud.CloudError as exc:
            result: object = exc
        else:
            result = job
        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=submit) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert len(outcomes) == workers
    wins = [o for o in outcomes if isinstance(o, dict)]
    losses = [o for o in outcomes if isinstance(o, _cloud.CloudError)]
    assert len(wins) == 1 and wins[0]["job_id"] == "cafebabe" and wins[0]["status"] == "running"
    assert len(losses) == workers - 1 and all("already exists" in str(e) for e in losses)
    assert [c["argv"][1] for c in cloud.calls()].count("exec") == 1


# --------------------------------------------------------------------------- #
# apply refuses a job with no recorded base commit
# --------------------------------------------------------------------------- #


def test_apply_refuses_when_the_initial_fetch_failed(cloud, tmp_path, capsys):
    origin = tmp_path / "remotes" / "acme" / "widgets.git"
    hidden = tmp_path / "remotes" / "hidden.git"
    origin.rename(hidden)  # the fetch at submit fails
    _git(cloud.repo, "update-ref", "-d", "refs/remotes/origin/main")
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    assert _jobs.find_job(store, _store.build_job_registry(store), job_id)["base_commit"] is None
    hidden.rename(origin)  # reachable again by apply time: still no unchecked fallback

    cloud.set_status("status: ready\nok\n")
    assert cli.main(["apply", job_id, "--db", str(cloud.db)]) == 1
    assert "no recorded base commit" in capsys.readouterr().err
    assert cli.main(["apply", job_id, "--db", str(cloud.db), "--rebase"]) == 1
    assert "no recorded base commit" in capsys.readouterr().err
    assert [c for c in cloud.calls() if c["argv"][1] == "apply"] == []
    assert not (_cloud.worktrees_dir(cloud.db) / job_id).exists()
    assert "cloud/" not in _git(cloud.repo, "branch", "--list")


# --------------------------------------------------------------------------- #
# every CloudError and every cloud CLI print is redacted
# --------------------------------------------------------------------------- #

_BEARER = "Bearer abcdefghij0123456789KLMN"


def test_exit_zero_submit_without_handle_is_redacted(cloud, monkeypatch, capsys):
    def leaky(self, *args, **kwargs):
        assert args[0] == "exec"
        return 0, f"Authorization: {_BEARER}\nqueued, but no task link printed\n", ""

    monkeypatch.setattr(_cloud.CodexCloud, "_run", leaky)
    assert _run_cloud(cloud, "--json") == 2
    captured = capsys.readouterr()
    assert "abcdefghij0123456789KLMN" not in captured.err + captured.out
    assert "[redacted]" in captured.err and "did not print a task URL" in captured.err
    records = _store.all_job_records(_store.build_store(cloud.db))
    assert len(records) == 1 and records[0]["status"] == "failed"
    assert "abcdefghij0123456789KLMN" not in json.dumps(records)


def test_cloud_error_messages_are_always_redacted():
    exc = _cloud.CloudError(f"provider said {_BEARER} token=sk-live-0123456789abcdef")
    assert "abcdefghij0123456789KLMN" not in str(exc) and "sk-live-0123456789abcdef" not in str(exc)
    assert str(exc).count("[redacted]") == 2


def test_status_result_and_apply_output_is_redacted(cloud, capsys):
    job_id = _submit(cloud, capsys)
    cloud.set_status("status: ready\nall done\n")
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    _cloud.refresh(store, registry, _jobs.find_job(store, registry, job_id))
    meta = _store.read_meta(store, job_id)
    meta["cloud_status"] = f"ready ({_BEARER})"  # e.g. a record written by an older version
    _store.write_meta(store, job_id, meta)
    record = registry.find(job_id)
    registry.write(job_id, record.get("objective", ""), tool_name="codex", status="done",
                   result=f"done; used {_BEARER}", engine="codex",
                   extra={"where": "cloud", "cloud_handle": record.get("cloud_handle")})
    for argv in (["status", job_id], ["status", job_id, "--json"], ["result", job_id], ["result", job_id, "--json"],
                 ["apply", job_id, "--branch", "token=sk-live-0123456789abcdef..bad"]):
        cli.main([*argv, "--db", str(cloud.db)])
        captured = capsys.readouterr()
        assert "abcdefghij0123456789KLMN" not in captured.out + captured.err, argv
        assert "sk-live-0123456789abcdef" not in captured.out + captured.err, argv
    assert cli.main(["status", job_id, "--json", "--db", str(cloud.db)]) == 0
    json.loads(capsys.readouterr().out)  # still valid JSON after redaction

# --------------------------------------------------------------------------- #
# durable cloud final reports
# --------------------------------------------------------------------------- #


def test_cloud_report_is_extracted_from_unified_diff():
    diff = (
        "diff --git a/.bridge/report.md b/.bridge/report.md\n"
        "new file mode 100644\n--- /dev/null\n+++ b/.bridge/report.md\n"
        "@@ -0,0 +1,2 @@\n+# Final report\n+Everything passed.\n"
        "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new\n"
    )
    report, files = _cloud.report_from_diff(diff)
    assert report == "# Final report\nEverything passed."
    assert files == ["src/app.py"]


def test_empty_diff_has_no_report_or_code_files():
    assert _cloud.report_from_diff("") == (None, [])


# Exact text the Codex CLI printed in production on 2026-11-18 (jobs c2a1560c, 250cee24).
_REAL_429 = ('Error: http error: get_task_details failed: GET https://chatgpt.com/backend-api/wham/tasks/'
             'task_e_6afdff034b208330849aabffd97c17c4 failed: 429 Too Many Requests; '
             'content-type=application/json; body={"detail":"Rate limit exceeded"}')


def test_real_cli_429_status_text_keeps_job_running(cloud, monkeypatch, capsys):
    job_id = _submit(cloud, capsys)
    monkeypatch.setattr(_cloud.CodexCloud, "_run", lambda _self, *_args, **_kwargs: (1, _REAL_429, ""))

    assert cli.main(["status", job_id, "--db", str(cloud.db), "--json"]) == 0
    job = json.loads(capsys.readouterr().out)
    assert job["status"] == "running"
    assert "429 Too Many Requests" in job["last_poll_error"]


def test_resync_recovers_job_failed_with_real_cli_429_text(cloud, capsys):
    job_id = _submit(cloud, capsys)
    store = _store.build_store(cloud.db)
    registry = _store.build_job_registry(store)
    meta = _store.read_meta(store, job_id) or {}
    meta.pop("last_poll_error", None)
    _cloud._write(store, registry, job_id, meta, status="failed", error=f"cloud task Error: {_REAL_429}")
    cloud.set_status("status: ready\nRecovered result.\n")

    assert cli.main(["resync", job_id, "--db", str(cloud.db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"


def test_branch_check_reports_missing_checkout(tmp_path):
    from lazytools.code_bridge import _cloud

    with pytest.raises(_cloud.CheckoutMissingError, match="checkout folder missing"):
        _cloud._check_branch_name(tmp_path / "gone", "cloud/12345678")
    _cloud._check_branch_name(tmp_path, "cloud/12345678")
    with pytest.raises(_cloud.CloudError, match="not a valid branch name"):
        _cloud._check_branch_name(tmp_path, "bad branch")
