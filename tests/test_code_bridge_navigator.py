from __future__ import annotations

import json
import sys
from dataclasses import replace

import pytest

from lazytools.code_bridge._navigator import (
    CheckResult,
    Head,
    Navigator,
    exit_status,
    resync_and_land_cloud_job,
    run_reviewer_command,
)
from lazytools.code_bridge._review import Finding, Review


class FakeBackend:
    def __init__(self, heads, reviews, check_codes=(0,)):
        self.heads = iter(heads)
        self.reviews = iter(reviews)
        self.check_codes = iter(check_codes)
        self.saved = []
        self.fixed = []
        self.landed = []

    def resync_and_land(self, job_id):
        self.landed.append(job_id)
        return next(self.heads)

    def review(self, head):
        return next(self.reviews)

    def relaunch_fix(self, head, brief):
        self.fixed.append((head, brief))
        return f"fix-{len(self.fixed)}"

    def run_check(self, command):
        return CheckResult(command, next(self.check_codes))

    def save(self, record):
        self.saved.append(replace(record, reviewed_heads=list(record.reviewed_heads), checks=list(record.checks)))


def test_poll_failed_job_is_resynced_landed_reviewed_and_checked_by_fake_provider():
    backend = FakeBackend([Head("abc", "codex", 42)], [Review("claude")])
    result = Navigator(backend, checks=("pytest contract",)).run("poll-failed-job")

    assert result.status == "merge-ready" and exit_status(result) == 0
    assert backend.landed == ["poll-failed-job"]
    assert result.reviewed_heads == ["abc"]
    assert backend.saved[-1].review_independence == "different-model"
    assert [check.command for check in result.checks] == ["pytest contract"]


def test_review_fix_review_stops_at_round_cap_and_records_escalation():
    backend = FakeBackend(
        [Head(f"head-{n}", "codex", 42) for n in range(3)],
        [Review("claude", (Finding("P2", f"finding {n}"),)) for n in range(3)],
    )
    result = Navigator(backend, checks=("check",)).run("job")

    assert result.status == "round-cap" and exit_status(result) == 3
    assert result.rounds == 3 and len(backend.fixed) == 2
    assert result.escalation and result.escalation["reason"] == "review round cap reached (3)"
    assert result.escalation["review_independence"] == "different-model"
    assert all("same PR" in brief for _, brief in backend.fixed)


def test_p0_or_p1_escalates_to_owner_without_relaunching():
    backend = FakeBackend(
        [Head("abc", "claude", 9)],
        [Review("claude", (Finding("P1", "credentials exposed"), Finding("P2", "rename")),
                independence_level="same-provider-fresh")],
    )
    result = Navigator(backend, checks=("check",)).run("job")

    assert result.status == "escalated" and result.escalation
    assert result.escalation["findings"] == ["P1: credentials exposed"]
    assert result.escalation["review_independence"] == "same-provider-fresh"
    assert not backend.fixed


def test_each_new_head_gets_opposite_model_review_and_checks_gate_close():
    backend = FakeBackend(
        [Head("one", "codex", 7), Head("two", "codex", 7)],
        [Review("claude", (Finding("P2", "add test"),)), Review("claude")],
        check_codes=(0, 1, 0),
    )
    result = Navigator(backend, checks=("unit", "lint", "never-run")).run("job")

    assert result.reviewed_heads == ["one", "two"]
    assert result.status == "checks-failed" and exit_status(result) == 1
    assert [c.command for c in result.checks] == ["unit", "lint"]


@pytest.mark.parametrize("reported_level", ["unknown", "same-model", "different-model"])
def test_same_model_review_is_rejected_without_routing_evidence(reported_level):
    backend = FakeBackend([Head("abc", "codex", 1)], [Review("codex", independence_level=reported_level)])
    result = Navigator(backend, checks=("check",)).run("job")
    assert result.status == "failed"
    assert result.error == "independent review used the author model"
    assert backend.saved[-1].review_independence == "same-model"
    assert not result.checks


@pytest.mark.parametrize("reported_level", ["opposite-engine", "same-provider-fresh"])
def test_routing_independence_is_accepted_with_matching_model_names(reported_level):
    backend = FakeBackend([Head("abc", "codex", 1)], [Review("codex", independence_level=reported_level)])
    result = Navigator(backend, checks=("check",)).run("job")
    assert result.status == "merge-ready"
    assert backend.saved[-1].review_independence == reported_level


def test_fix_must_land_on_same_pr():
    backend = FakeBackend(
        [Head("one", "codex", 1), Head("two", "codex", 2)],
        [Review("claude", (Finding("P2", "fix"),))],
    )
    result = Navigator(backend, checks=("check",)).run("job")
    assert result.status == "failed"
    assert result.error == "fix moved from PR #1 to PR #2"


@pytest.mark.parametrize("job_metadata, author_model, expected_level", [
    ({}, "codex", "different-model"),
    ({"review_independence": "opposite-engine"}, "sonnet", "opposite-engine"),
    ({"review_independence": "same-provider-fresh"}, "sonnet", "same-provider-fresh"),
    ({"review_independence": "invalid"}, "sonnet", "same-model"),
])
def test_configured_reviewer_command_passes_head_and_routing_evidence(tmp_path, job_metadata, author_model, expected_level):
    script = tmp_path / "reviewer.py"
    script.write_text(
        "import json, os\n"
        f"job_metadata = {job_metadata!r}\n"
        "print(json.dumps({'reviewer_engine': 'claude', 'reviewer_model': 'sonnet', "
        "'reviewer_session': os.environ['LAZYTOOLS_REVIEW_SESSION'], 'writer_session': 'writer-12', 'findings': "
        "[{'severity': 'P2', 'message': os.environ['LAZYTOOLS_REVIEW_HEAD'], 'file': 'example.py', 'line': 12}], "
        "**job_metadata}))\n",
        encoding="utf-8",
    )
    review = run_reviewer_command(f'"{sys.executable}" "{script}"', Head("deadbeef", author_model, 12), cwd=tmp_path)
    assert review == Review(
        reviewer_model="sonnet", reviewer_engine="claude", reviewed_sha="deadbeef",
        findings=(Finding("P2", "deadbeef", "example.py", 12),),
        verdict="findings", independence_level=expected_level,
    )


def test_review_for_a_different_head_is_rejected():
    backend = FakeBackend([Head("new", "codex", 1)], [Review("claude", reviewed_sha="old")])
    result = Navigator(backend, checks=("check",)).run("job")
    assert result.status == "failed"
    assert result.error == "review is for old, expected new"


def test_cloud_transition_resyncs_legacy_poll_failure_then_lands(monkeypatch):
    job = {
        "job_id": "deadbeef",
        "where": "cloud",
        "status": "failed",
        "last_poll_error": "temporary transport error",
        "cloud_handle": "task-1",
        "engine": "codex",
    }
    calls = []

    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda store, registry, ref: job)

    def resync(store, registry, value):
        calls.append("resync")
        return {**value, "status": "done"}

    monkeypatch.setattr("lazytools.code_bridge._cloud.resync", resync)
    monkeypatch.setattr(
        "lazytools.code_bridge._cloud_land.land_job",
        lambda store, registry, value, db_path=None: calls.append("land"),
    )
    monkeypatch.setattr(
        "lazytools.code_bridge._cloud._merged",
        lambda store, registry, job_id: {**job, "pushed_sha": "abc123", "pr_number": 8},
    )

    head = resync_and_land_cloud_job(object(), object(), "deadbeef")
    assert calls == ["resync", "land"]
    assert head == Head("abc123", "codex", 8)


def test_model_comparison_is_normalised_and_unknown_author_fails_closed():
    same = FakeBackend([Head("abc", " Codex ", 1)], [Review("CODEX")])
    assert Navigator(same, checks=("check",)).run("job").status == "failed"
    unknown = FakeBackend([Head("abc", "", 1)], [Review("claude")])
    result = Navigator(unknown, checks=("check",)).run("job")
    assert result.status == "failed" and "unknown" in result.error
    assert result.review_independence == "unknown"


def test_unrecognised_severity_escalates():
    backend = FakeBackend([Head("abc", "codex", 1)], [Review("claude", (Finding("urgent", "oops"),))])
    result = Navigator(backend, checks=("check",)).run("job")
    assert result.status == "escalated" and exit_status(result) == 3


def test_reviewer_requires_explicit_findings_list(tmp_path):
    script = tmp_path / "reviewer.py"
    script.write_text("import json; print(json.dumps({'reviewer_model': 'claude'}))", encoding="utf-8")
    import pytest
    with pytest.raises(ValueError, match="findings list"):
        run_reviewer_command(f'"{sys.executable}" "{script}"', Head("abc", "codex", 1), cwd=tmp_path)


def test_reviewer_must_attest_requested_session_and_writer_separation(tmp_path):
    script = tmp_path / "reviewer.py"
    script.write_text(
        "import json; print(json.dumps({'reviewer_model': 'claude', 'findings': [], "
        "'reviewer_session': 'ignored', 'writer_session': 'ignored'}))",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="requested review session"):
        run_reviewer_command(f'"{sys.executable}" "{script}"', Head("abc", "codex", 1), cwd=tmp_path)


def test_active_cloud_job_is_waited_for_before_landing(monkeypatch):
    job = {"job_id": "deadbeef", "where": "cloud", "status": "running", "engine": "codex"}
    calls = []
    monkeypatch.setattr("lazytools.code_bridge._jobs.find_job", lambda *args: job)
    monkeypatch.setattr("lazytools.code_bridge._cloud.wait_job", lambda *args, **kwargs: calls.append("wait") or {**job, "status": "done"})
    monkeypatch.setattr("lazytools.code_bridge._cloud_land.land_job", lambda *args, **kwargs: calls.append("land"))
    monkeypatch.setattr("lazytools.code_bridge._cloud._merged", lambda *args: {**job, "pushed_sha": "abc", "pr_number": 1})
    assert resync_and_land_cloud_job(object(), object(), "deadbeef").sha == "abc"
    assert calls == ["wait", "land"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang fakes for gh and the reviewer")
def test_navigate_cli_integration_with_fake_gh_and_reviewer(tmp_path, monkeypatch, capsys):
    import os
    import subprocess

    from lazytools.code_bridge.cli import main

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=source, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    (source / "ok.txt").write_text("ok\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=source, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()

    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\nimport json, os, subprocess, sys\n"
        "a=sys.argv[1:]\n"
        "if a[:2] == ['repo','clone']:\n"
        " subprocess.run(['git','clone','-q',os.environ['FAKE_SOURCE'],a[3]],check=True); print(''); raise SystemExit\n"
        "if a[:2] == ['pr','view']:\n"
        " print(json.dumps({'number':7,'state':'OPEN','headRefOid':os.environ['FAKE_SHA'],"
        "'headRefName':'main','baseRefName':'main','isCrossRepository':False})); raise SystemExit\n"
        "if 'issues/7/comments' in ' '.join(a):\n"
        " print(json.dumps([{'body':'<!-- independent-review v1 -->'}])); raise SystemExit\n"
        "if 'pulls/7/comments' in ' '.join(a): print('[]'); raise SystemExit\n"
        "raise SystemExit('unexpected gh '+repr(a))\n", encoding="utf-8")
    reviewer = bindir / "reviewer"
    reviewer.write_text(
        "#!/usr/bin/env python3\nimport json, os\n"
        "print(json.dumps({'reviewer_model':'claude','findings':[],"
        "'reviewer_session':os.environ['LAZYTOOLS_REVIEW_SESSION'],'writer_session':'writer'}))\n",
        encoding="utf-8",
    )
    gh.chmod(0o755)
    reviewer.chmod(0o755)
    monkeypatch.setenv("GH_BIN", str(gh))
    monkeypatch.setenv("FAKE_SOURCE", str(source))
    monkeypatch.setenv("FAKE_SHA", sha)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])

    code = main(["navigate", "--repo", "owner/repo", "--pr", "7", "--reviewer-cmd", "reviewer",
                 "--checks", "test -f ok.txt", "--fix-engine", "codex"])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "merge-ready"


def test_split_command_strips_windows_quotes(monkeypatch):
    from lazytools.code_bridge import _navigator

    monkeypatch.setattr(_navigator.os, "name", "nt")
    command = r'"C:\Program Files\py.exe" "C:\x y\r.py" --flag'
    assert _navigator._split_command(command) == [r"C:\Program Files\py.exe", r"C:\x y\r.py", "--flag"]


def test_split_command_keeps_windows_path_backslashes(monkeypatch):
    from lazytools.code_bridge import _navigator

    monkeypatch.setattr(_navigator.os, "name", "nt")
    command = (
        r'"C:\Program Files\nodejs\npm.cmd" '
        r'C:\new\npm.cmd C:\tools\tab.cmd C:\bin\build.cmd "argument with spaces"'
    )
    assert _navigator._split_command(command) == [
        r"C:\Program Files\nodejs\npm.cmd",
        r"C:\new\npm.cmd",
        r"C:\tools\tab.cmd",
        r"C:\bin\build.cmd",
        "argument with spaces",
    ]


def test_split_command_preserves_posix_single_quote_grouping(monkeypatch):
    from lazytools.code_bridge import _navigator

    monkeypatch.setattr(_navigator.os, "name", "posix")
    assert _navigator._split_command("python -c 'import sys; sys.exit(1)'") == [
        "python", "-c", "import sys; sys.exit(1)"
    ]
