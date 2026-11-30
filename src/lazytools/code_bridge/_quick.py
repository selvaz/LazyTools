"""The deliberately small, one-task code-bridge speed path."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from lazybridge import Store

from lazytools.code_bridge import _cloud, _installed, _review_choice, _reviewer_memory
from lazytools.code_bridge._independent_review import REVIEW_MARKER
from lazytools.code_bridge._independent_review import verdict as _verdict
from lazytools.code_bridge._navigator import _split_command
from lazytools.projects.plan_edit import _board_key
from lazytools.projects.records import adopt_existing_project, get_project


@dataclass
class QuickSummary:
    task: str
    writer_job: str | None = None
    repair_job: str | None = None
    review_job: str | None = None
    checks: list[dict[str, Any]] | None = None
    verdict: str | None = None
    pr_url: str | None = None
    merge_gate: str | None = None
    error: str | None = None


def _run(argv: list[str], *, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=check)


def _job(task: str, clone: Path, tier: str, where: str, *, review_of: str | None = None,
         engine: str | None = None, session: str | None = None) -> dict[str, Any]:
    argv = [sys.executable, "-m", "lazytools.code_bridge", "run", "--cwd", str(clone),
            "--where", where, "--root", str(clone), "--tier", tier, "--json", "--wait-for-slot",
            "--task", task]
    if engine and not review_of:
        argv += ["--engine", engine]
    if review_of:
        argv += ["--review-of", review_of, "--profile", "review", "--intentional-review"]
    if session:
        argv += ["--session", session]
    completed = _run(argv, check=False)
    records = []
    for line in completed.stdout.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append(value)
    identity = next((r for r in records if r.get("engine") and r.get("job_id")), None)
    terminal = next((r for r in records if r.get("event") == "result"), None)
    if completed.returncode:
        job_id = (terminal or {}).get("job_id") or (identity or {}).get("job_id")
        error = (terminal or {}).get("error")
        if not error and job_id:
            result = _run([sys.executable, "-m", "lazytools.code_bridge", "result", str(job_id), "--json"], check=False)
            try:
                result_record = json.loads(result.stdout)
                if isinstance(result_record, dict):
                    error = result_record.get("error")
            except json.JSONDecodeError:
                pass
        stderr = "\n".join(line for line in completed.stderr.splitlines() if not line.startswith(
            ("brief-check: warn", "local launch:", "code bridge: no per-job temp dir")
        )).strip()
        parts = [str(error)] if error else []
        if job_id:
            parts.append(f"job {job_id}")
        if stderr:
            parts.append(stderr)
        raise RuntimeError("\n".join(parts) or completed.stdout.strip() or "bridge job failed")
    if not identity or not terminal or terminal.get("job_id") != identity["job_id"]:
        raise RuntimeError("bridge job returned incomplete or mismatched JSON records")
    if terminal.get("status") != "done" or not terminal.get("result_path"):
        raise RuntimeError(str(terminal.get("error") or "bridge job has no persisted result"))
    return {**identity, **terminal, "engine": identity["engine"],
            "result": Path(terminal["result_path"]).read_text(encoding="utf-8")}


def _promote_review_session(engine: str, clone: Path, source: Path, old_alias: str, new_alias: str) -> None:
    """Make a pre-PR review conversation discoverable by the standard PR alias."""
    from lazybridge.engines.sessions import default_session_registry

    registry = default_session_registry()
    native_id = registry.resolve(engine, clone, old_alias)
    if not native_id:
        raise RuntimeError("review completed without a registered session identity")
    registry.bind(engine, clone, new_alias, native_id)
    registry.bind(engine, source, new_alias, native_id)



def _projects_store() -> Store:
    path = Path(os.environ.get("LAZYTOOLS_PROJECTS_STORE_DB", Path.home() / ".lazytools" / "projects.sqlite"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return Store(db=str(path))


def _record_task(project: str, repo: str, brief: str, checks: list[str], where: str) -> tuple[Store, str]:
    store = _projects_store()
    if get_project(store, project) is None:
        adopt_existing_project(store, project_id=project, title=f"Quick changes for {repo}",
                               objective="Safely deliver small, low-risk changes.",
                               adoption_reason="Created by the code-bridge speed path")
    key = _board_key(project)
    raw = store.read(key) or {"tasks": [], "plan_events": [], "updated_at": time.time()}
    task_key = f"quick-{int(time.time() * 1000)}"
    raw["tasks"].append({"task_id": task_key, "text": brief, "status": "todo", "result": "", "error": "",
                         "attempts": 0, "owner": None, "checks": checks, "requested_placement": where,
                         "repo": repo, "created_at": time.time()})
    raw["updated_at"] = time.time()
    store.write(key, raw)
    return store, f"{project}/{task_key}"


def _finish_task(store: Store, task_ref: str, pr_url: str) -> None:
    project, task_id = task_ref.split("/", 1)
    key = _board_key(project)
    raw = store.read(key)
    for task in raw["tasks"]:
        if task.get("task_id") == task_id:
            task.update(status="done", result=pr_url, evidence={"pr_url": pr_url}, completed_at=time.time())
            break
    raw["updated_at"] = time.time()
    store.write(key, raw)


def _checks(commands: list[str], clone: Path) -> tuple[bool, list[dict[str, Any]]]:
    results = []
    for command in commands:
        try:
            argv = _split_command(command)
            if not argv:
                raise ValueError("empty check command")
            proc = subprocess.run(argv, cwd=clone, shell=False, text=True, capture_output=True)
            ok, output = proc.returncode == 0, proc.stdout + proc.stderr
        except (OSError, ValueError) as exc:
            ok, output = False, str(exc)
        results.append({"command": command, "ok": ok,
                        "output": _cloud.redact(output)[-12000:]})
    return all(item["ok"] for item in results), results


def _ready_head(clone: Path, base: str) -> str:
    head = _run(["git", "rev-parse", "HEAD"], cwd=clone).stdout.strip()
    if head == base or _run(["git", "merge-base", "--is-ancestor", base, head], cwd=clone, check=False).returncode:
        raise RuntimeError("writer must produce at least one commit beyond the base")
    if _run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=clone).stdout.strip():
        raise RuntimeError("working tree must be clean before push and review")
    return head



def execute(args: Any) -> QuickSummary:
    if args.where != "local":
        raise ValueError("quick supports local execution only")
    slug, sep, source = args.repo_root.partition("=")
    if not sep or not slug or not source:
        raise ValueError("--repo-root must be SLUG=PATH")
    source_path = Path(source).expanduser().resolve()
    safe_name = re.sub(r"[^a-z0-9-]+", "-", source_path.name.lower()).strip("-")
    project = args.project or f"quick-{safe_name}"
    brief = Path(args.task[1:]).read_text(encoding="utf-8") if args.task.startswith("@") else args.task
    store, task_ref = _record_task(project, slug, brief, args.check, args.where)
    summary = QuickSummary(task=task_ref, checks=[])
    root = Path(tempfile.gettempdir()) / "lazytools-quick-worktrees"
    root.mkdir(parents=True, exist_ok=True)
    clone = Path(tempfile.mkdtemp(prefix="quick-", dir=root)) / source_path.name
    remote = _run(["git", "remote", "get-url", "origin"], cwd=source_path, check=False).stdout.strip()
    _run(["git", "clone", "--no-local", remote or str(source_path), str(clone)])
    branch = f"lazytools/quick-{int(time.time())}"
    _run(["git", "switch", "-c", branch], cwd=clone)
    base = _run(["git", "rev-parse", "HEAD"], cwd=clone).stdout.strip()
    writer = _job(brief, clone, args.tier, args.where)
    summary.writer_job = str(writer["job_id"])
    writer_engine = str(writer.get("engine") or "")
    reviewer = _review_choice.opposite_engine(writer_engine)
    passed, summary.checks = _checks(args.check, clone)
    if not passed:
        failures = "\n\n".join(f"$ {r['command']}\n{r['output']}" for r in summary.checks if not r["ok"])
        repair = _job(f"Repair the failed required checks once.\n\n{failures}", clone, args.tier, args.where,
                      engine=writer_engine)
        summary.repair_job = str(repair["job_id"])
        passed, summary.checks = _checks(args.check, clone)
    if not passed:
        summary.error = "required checks still fail after one repair attempt"
        return summary
    if reviewer not in _installed.installed_engines():
        summary.error = f"opposite engine unavailable: {reviewer} is required to review {writer_engine}"
        return summary
    head = _ready_head(clone, base)
    commit_range = f"{base}..{head}"
    commits = _run(["git", "log", "--format=%H %s", commit_range], cwd=clone).stdout.strip()
    review_prompt = (f"{_reviewer_memory.FOLLOW_UP}\n\n"
                     f"Read-only independent review of the full change from base {base} to head {head}. "
                     f"Review `git diff {commit_range}`.\nCommits in this range:\n{commits}\n\n"
                     "Report findings and include exactly one line "
                     "'verdict: no-blocking' or 'verdict: blocking'.")
    use_memory = not bool(getattr(args, "no_reviewer_memory", False)) and _reviewer_memory.enabled()
    reviewer_session = _reviewer_memory.session(slug, task_ref) if use_memory else None
    writer_session = str(writer.get("session_name") or "") or None
    _reviewer_memory.assert_not_writer(reviewer_session or "fresh", writer_session)
    review = _job(review_prompt, clone, args.tier, args.where,
                  review_of=summary.repair_job or summary.writer_job, session=reviewer_session)
    summary.review_job = str(review["job_id"])
    if review["engine"] != reviewer:
        raise RuntimeError("review job did not use the opposite engine")
    review_text = str(review.get("result") or review.get("output") or "")
    summary.verdict = _verdict(review_text)
    if summary.verdict == "blocking":
        summary.error = "independent review found blocking issues"
        return summary
    if _ready_head(clone, base) != head:
        raise RuntimeError("review changed HEAD; refusing to push an unreviewed commit")
    _run(["git", "push", "-u", "origin", f"{head}:refs/heads/{branch}"], cwd=clone)
    title = next((line.lstrip("# ").strip() for line in brief.splitlines() if line.strip()), "Quick change")
    pr = _run(["gh", "pr", "create", "--head", branch, "--title", title[:120], "--body", brief], cwd=clone)
    summary.pr_url = pr.stdout.strip().splitlines()[-1]
    if reviewer_session:
        pr_number = summary.pr_url.rstrip("/").rsplit("/", 1)[-1]
        pr_session = _reviewer_memory.session(slug, pr_number)
        _promote_review_session(reviewer, clone, source_path, reviewer_session, pr_session)
        reviewer_session = pr_session
    findings = "\n".join(line for line in review_text.splitlines() if not re.match(r"(?i)^verdict:", line))
    comment = (f"{REVIEW_MARKER}\nauthor: {writer_engine}\nreviewer: {reviewer}\nbase: {base}\nhead: {head}\n"
               f"reviewer_session: {reviewer_session or 'fresh'}\n"
               f"verdict: {summary.verdict}\n\n{findings}")
    _run(["gh", "pr", "comment", summary.pr_url, "--body", comment], cwd=clone)
    summary.merge_gate = ("Run your repository merge gate (for example safe_merge.sh <Repo> <PR>, "
                          "then a separate --ack <token> --merge).")
    _finish_task(store, task_ref, summary.pr_url)
    return summary


def command(args: Any) -> int:
    try:
        summary = execute(args)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        summary = QuickSummary(task="", error=str(exc), checks=[])
    payload = asdict(summary)
    if args.json:
        print(json.dumps(payload))
    else:
        for key, value in payload.items():
            if value not in (None, [], ""):
                print(f"{key.replace('_', ' ')}: {value}")
    return 0 if summary.pr_url else 1


__all__ = ["QuickSummary", "command", "execute"]
