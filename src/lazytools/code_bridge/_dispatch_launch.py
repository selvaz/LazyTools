"""Local and cloud job launches for the project dispatcher."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Lock
from typing import Any, Protocol

from lazytools.code_bridge import (
    _cloud,
    _cloud_land,
    _dispatch_workspace,
    _gh,
    _installed,
    _jobs,
    _registry,
    _review_choice,
    _store,
    _task,
)
from lazytools.code_bridge._independent_review import verdict as review_verdict
from lazytools.code_bridge._jobs import UNKNOWN_OUTCOME_MARKER
from lazytools.projects.task_service import TaskPrincipal

_ORIGINAL_SUBPROCESS_RUN = subprocess.run
CLOUD_POLL_SECONDS = 30.0  # minimum spacing of provider status polls for one cloud job
# Stop adopting unreachable handles after two hours without a successful status poll.
CLOUD_ADOPTION_MAX_AGE = 2 * 3600.0
CLOUD_CLAIM_ENV = "LAZYTOOLS_CODE_BRIDGE_CLOUD_CLAIM"
# A retry that could not load the failed attempt's conversation: start a fresh one instead.
RESUME_FAILURES = ("use a new session alias", "Local launch binding changed", "Governed Claude resume requires",
                   "No conversation found", "thread not found", "no rollout found",
                   "thread-store internal error", "failed to read session metadata")
UNCERTAIN_SESSION_FAILURES = ("app server exited", "engine exited", "engine aborted", "unknown outcome",
                              UNKNOWN_OUTCOME_MARKER, "thread-store internal error", "failed to read session metadata")
RESUME_PROMPT = ("Your previous turn on this task was interrupted by the system (an engine or dispatcher "
                 "failure, not a review). Your work so far is kept in this checkout. Continue the task from "
                 "where you stopped: check `git status` and `git log`, finish the work, run the tests and commit.")


def _resumes(continuation: dict[str, Any] | None, engine_family: Any) -> bool:
    """True when an attempt launched with this continuation resumes the failed attempt's conversation."""
    if not continuation or continuation.get("fresh") or not continuation.get("native_id") or not engine_family:
        return False
    return continuation.get("engine") == ("claude" if engine_family == "claude_code" else engine_family)


def uncertain_session_failure(reason: str) -> bool:
    """Whether an infra failure leaves an engine conversation unsafe to resume."""
    folded = reason.casefold()
    return any(marker in folded for marker in UNCERTAIN_SESSION_FAILURES)


def resumable(job: dict[str, Any], launch_mode: str | None) -> bool:
    # Claimed auto launches are governed. Only an explicitly legacy Claude job
    # can resume across dispatch workers.
    return job.get("engine") not in ("claude", "claude_code") or (
        launch_mode == "legacy" and job.get("launch_mode") not in ("auto", "governed")
    )


class RepositoryMismatch(ValueError):
    """The repository a cloud task would act on is not the task's repository."""


class CloudSlotUnavailable(RuntimeError):
    """Another submit took the slot before the cloud provider was called."""


def _recent_cloud_job(job: dict[str, Any]) -> bool:
    last_success = job.get("last_successful_poll_at")
    if last_success is None and not job.get("last_poll_error") and job.get("status") != "failed":
        last_success = job.get("last_polled_at")  # successful poll recorded before the separate timestamp existed
    last_contact = last_success or job.get("submitted_at") or job.get("created_at") or 0
    return time.time() - float(last_contact) <= CLOUD_ADOPTION_MAX_AGE


def cloud_repo(repo_roots: dict[str, Path], task: dict[str, Any]) -> Path:
    """The checkout a cloud task acts on: its --repo-root mapping, verified against the task's `repo`.

    The cloud job takes its repository from this checkout, so there is no fallback to the
    dispatcher's own checkout: a wrong one would publish the work to another repository.
    """
    repo = str(task.get("repo") or "")
    if not repo:
        raise RepositoryMismatch("cloud task names no repository")
    root = next((path for slug, path in repo_roots.items() if slug.casefold() == repo.casefold()), None)
    if root is None:
        raise RepositoryMismatch(f"no --repo-root mapping for the task's repository {repo}")
    try:
        _task.check_repo(_cloud.repo_root(root), repo, label="Cloud")  # the rule local launches apply
    except Exception as exc:
        raise RepositoryMismatch(str(exc)) from exc
    return root


class Launcher(Protocol):
    def launch(self, task: dict[str, Any], claim: dict[str, Any]) -> str: ...
    def job(self, job_ref: str) -> dict[str, Any] | None: ...
    def find(self, task_id: str, attempt: int) -> dict[str, Any] | None: ...


class BridgeLauncher:
    """Launch the existing CLI and inspect its durable job records."""
    def __init__(self, db: str | None, principal: TaskPrincipal, project_id: str, *,
                 repo_roots: dict[str, Path] | None = None, worktree_root: Path | None = None,
                 registry_db: str | None = None, launch_mode: str | None = None):
        self.db = db
        self.registry_db = registry_db
        self.launch_mode = launch_mode
        self.conflicts: dict[str, str] = {}
        self.base_commits: dict[str, str] = {}  # task -> commit its checkout started from
        self.replaced_checkouts: dict[str, str] = {}
        self.stale_bases: dict[str, str] = {}  # task -> why its source could not be brought up to date
        self._stale_sources: dict[Path, str] = {}  # reported once until the reason changes
        self.principal = principal
        self.project_id = project_id
        self.repo_roots = repo_roots or {}
        self.worktree_root = worktree_root
        self.cloud_checkouts: set[Path] = set()  # acceptance clones this launcher allocated
        self._review_processes: set[subprocess.Popen[str]] = set()
        self._review_processes_lock = Lock()
        self._reviews_cancelled = False

    def _run_review_command(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        # Keep the subprocess seam used by embedders and tests, while normal
        # operation retains a process handle that shutdown can terminate.
        if subprocess.run is not _ORIGINAL_SUBPROCESS_RUN:
            return subprocess.run(command, text=True, capture_output=True, check=False, timeout=45 * 60)
        with self._review_processes_lock:
            if self._reviews_cancelled:
                return subprocess.CompletedProcess(command, 1, "", "review cancelled during shutdown")
            process = subprocess.Popen(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self._review_processes.add(process)
        try:
            stdout, stderr = process.communicate(timeout=45 * 60)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
        finally:
            with self._review_processes_lock:
                self._review_processes.discard(process)
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def cancel_reviews(self) -> None:
        """Terminate review subprocesses when dispatcher shutdown is requested."""
        with self._review_processes_lock:
            self._reviews_cancelled = True
            processes = tuple(self._review_processes)
        for process in processes:
            process.kill()

    @staticmethod
    def _git(repo: Path, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=False)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"git {' '.join(args)} failed")
        return result.stdout.strip()

    @staticmethod
    def _refresh_source(repo: Path) -> str | None:
        """Fetch the source's origin and fast-forward its base branch (origin's default branch).

        Returns why the source stays behind origin, or None when it is current or has no origin.
        The source is only written when it is clean and on that branch, and only fast-forward.
        """
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}  # never prompt

        def git(*argv: str) -> subprocess.CompletedProcess[str]:
            try:
                return subprocess.run(["git", "-C", str(repo), *argv], text=True, capture_output=True,
                                      check=False, env=env, timeout=120)
            except subprocess.TimeoutExpired:
                return subprocess.CompletedProcess(argv, 1, "", "timed out")

        def failed(action: str, result: subprocess.CompletedProcess[str]) -> str:
            return f"{action} failed: {' '.join(_cloud.redact(result.stderr).split())[:200]}"

        if git("remote", "get-url", "origin").returncode:
            return None
        fetched = git("fetch", "--quiet", "origin")
        if fetched.returncode:
            return failed("fetch from origin", fetched)
        head = git("ls-remote", "--symref", "origin", "HEAD")
        match = re.search(r"^ref: refs/heads/(\S+)\s+HEAD$", head.stdout, re.MULTILINE)
        if match is None:
            return failed("reading origin's default branch", head)
        base = match.group(1)
        target = f"refs/remotes/origin/{base}"
        if git("merge-base", "--is-ancestor", target, "HEAD").returncode == 0:
            return None  # the commit tasks start from already has everything on origin
        current = git("branch", "--show-current").stdout.strip()
        if current != base:
            return f"source is on {current or 'a detached HEAD'}, not {base}"
        status = git("status", "--porcelain")
        if status.returncode or status.stdout.strip():
            return "source checkout is dirty"
        if git("merge-base", "--is-ancestor", "HEAD", target).returncode:
            return f"source {base} has diverged from origin/{base}"
        merged = git("merge", "--ff-only", "--quiet", target)
        return failed("fast-forward", merged) if merged.returncode else None

    def _checkout(self, task: dict[str, Any]) -> Path:
        repo = self.repo_roots.get(str(task.get("repo"))) or Path.cwd()
        task_name = str(task["task_id"]).rsplit("/", 1)[-1]
        safe_project = re.sub(r"[^A-Za-z0-9_.-]+", "-", self.project_id)
        safe_task = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_name)
        root = self.worktree_root or repo.parent / "_dispatch"
        repair_checkout = (task.get("attempt_continuation") or {}).get("repair_checkout")
        checkout = Path(repair_checkout) if repair_checkout else root / safe_project / safe_task
        if repair_checkout and (
            checkout.resolve().parent != (root / safe_project / ".cloud-accept").resolve() or not checkout.is_dir()
        ):
            raise RuntimeError("The checkout prepared for cloud check repair is unavailable")
        preserved = task.get("preserved_commit") or task.get("preserved_branch")
        if checkout.exists() and not (preserved or repair_checkout) and (reason := self._checkout_reuse_error(checkout)):
            evidence = checkout.with_name(f".{checkout.name}~rejected-{time.time_ns()}")
            checkout.rename(evidence)
            self.replaced_checkouts[str(task["task_id"])] = f"moved {checkout} to {evidence}: {reason}"
        if not checkout.exists():
            if not preserved:
                # Only a fresh clone starts from the source base; preserved work keeps its own.
                why = self._refresh_source(repo)
                if why is None:
                    self._stale_sources.pop(repo, None)
                elif self._stale_sources.get(repo) != why:
                    self._stale_sources[repo] = self.stale_bases[str(task["task_id"])] = why
            self._create_checkout(task, repo, checkout, safe_project, safe_task)
        elif preserved:
            self._restore_preserved(task, checkout, self._git(checkout, "config", "--get", "dispatch.branch"))
        elif not repair_checkout:
            # A new attempt in an existing checkout must add its own commits.
            self._git(checkout, "tag", "-f", "dispatch-base", "HEAD")
        base_tag = subprocess.run(["git", "-C", str(checkout), "rev-parse", "-q", "--verify",
                                   "dispatch-base^{commit}"], text=True, capture_output=True, check=False)
        if base_tag.returncode == 0:
            self.base_commits[str(task["task_id"])] = base_tag.stdout.strip()
        return checkout

    def _checkout_reuse_error(self, checkout: Path) -> str | None:
        if not (checkout / ".git").is_dir():
            return "missing checkout Git directory"
        try:
            branch = self._git(checkout, "config", "--local", "--get", "dispatch.branch")
            if not branch or self._git(checkout, "branch", "--show-current") != branch:
                return "HEAD is not on the configured dispatch branch"
            self._git(checkout, "rev-parse", "--verify", "HEAD^{commit}")
        except RuntimeError:
            return "missing dispatch branch configuration or unreadable HEAD"
        if not _dispatch_workspace._checkout_is_clean(checkout):
            return "checkout is dirty or its status could not be read"
        return None

    def _restore_preserved(self, task: dict[str, Any], checkout: Path, branch: str) -> None:
        """Put the interrupted attempt's commit on the task branch with its original dispatch-base.

        The preserved history already contains any dependency merges (and their resolution),
        so nothing is replayed, and the base is the recorded one, never the source's current state.
        """
        preserved = str(task.get("preserved_commit") or task.get("preserved_branch"))
        # A recreated clone has the source branch as a remote-tracking ref.
        if not task.get("preserved_commit") and subprocess.run(
            ["git", "-C", str(checkout), "show-ref", "--verify", "--quiet", f"refs/heads/{preserved}"],
            check=False,
        ).returncode != 0:
            preserved = f"origin/{preserved}"
        self._git(checkout, "checkout", "--quiet", "-B", branch, preserved)
        if task.get("preserved_base"):
            self._git(checkout, "tag", "-f", "dispatch-base", str(task["preserved_base"]))

    def _create_checkout(self, task: dict[str, Any], repo: Path, checkout: Path,
                         safe_project: str, safe_task: str) -> Path:
        checkout.parent.mkdir(parents=True, exist_ok=True)
        # Only this task can claim this checkout. Never reuse the path of an interrupted clone.
        prefix = f".{checkout.name}~tmp-"
        for stale in checkout.parent.glob(f"{prefix}*"):
            if os.name == "nt":  # Git objects are read-only on Windows.
                for directory, _, files in os.walk(stale):
                    for name in files:
                        path = Path(directory) / name
                        if not path.is_symlink():
                            path.chmod(stat.S_IREAD | stat.S_IWRITE)
            shutil.rmtree(stale)
        staging = Path(tempfile.mkdtemp(prefix=prefix, dir=checkout.parent))
        conflict = self._populate_checkout(task, repo, staging, safe_project, safe_task)
        staging.rename(checkout)
        if conflict:
            self.conflicts[str(task["task_id"])] = conflict
        return checkout

    def _populate_checkout(self, task: dict[str, Any], repo: Path, checkout: Path,
                           safe_project: str, safe_task: str) -> str | None:
        dependencies = task.get("dependencies", [])
        commits = [str(item["artifact_ref"]) for item in dependencies if item.get("artifact_ref")]
        assigned = task.get("assigned_branch")
        branch = assigned or f"dispatch/{safe_project}/{safe_task}"
        branch_exists = subprocess.run(
            ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            check=False,
        ).returncode == 0
        base = commits[0] if commits else (f"origin/{branch}" if branch_exists else None)
        if not base:
            # No dependency and no assigned branch: start from the commit the source
            # checkout is on (the branch the operator pointed the dispatcher at). A
            # remote-tracking ref of the source does not exist in the clone.
            base = self._git(repo, "rev-parse", "HEAD")
        # A local clone, not a linked worktree: its .git lives inside the checkout, so a
        # sandboxed agent can commit there (a linked worktree keeps its index and merge
        # state under the main repository, outside the sandbox).
        # Clearing read-only attributes during Windows cleanup must affect only this clone.
        copy_objects = ("--no-hardlinks",) if os.name == "nt" else ()
        self._git(repo, "clone", "--quiet", "--local", "--no-checkout", *copy_objects, str(repo), str(checkout))
        origin = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                                text=True, capture_output=True, check=False).stdout.strip()
        if origin:
            self._git(checkout, "remote", "set-url", "origin", origin)  # the claim checks the repo slug
        self._git(checkout, "remote", "add", "dispatch-source", str(repo))
        # A clone does not inherit the source's local identity; dependency merges and
        # dispatcher commits need one (CI runners have no global identity).
        for key, fallback in (("user.name", "lazytools-dispatch"), ("user.email", "dispatch@lazytools.invalid")):
            value = subprocess.run(["git", "-C", str(repo), "config", "--get", key],
                                   text=True, capture_output=True, check=False).stdout.strip()
            if value or not subprocess.run(["git", "-C", str(checkout), "config", "--get", key],
                                           text=True, capture_output=True, check=False).stdout.strip():
                self._git(checkout, "config", key, value or fallback)
        for sibling in sorted(path for path in checkout.parent.iterdir()
                              if "~" not in path.name and (path / ".git").is_dir()):
            subprocess.run(["git", "-C", str(checkout), "fetch", "--quiet", str(sibling), "+HEAD:refs/dispatch/" + sibling.name],
                           text=True, capture_output=True, check=False)
        self._git(checkout, "config", "dispatch.branch", str(branch))  # publication checks it
        if task.get("preserved_commit") or task.get("preserved_branch"):
            # Never replay dependency merges or recompute the base for preserved work.
            self._restore_preserved(task, checkout, str(branch))
            return None
        self._git(checkout, "checkout", "--quiet", "-B", str(branch), str(base))
        for index, commit in enumerate(commits[1:], start=1):
            result = subprocess.run(
                ["git", "-C", str(checkout), "merge", "--no-edit", commit],
                text=True, capture_output=True, check=False,
            )
            if result.returncode:
                unmerged = self._git(checkout, "diff", "--name-only", "--diff-filter=U")
                if index == len(commits) - 1 and unmerged:
                    # Last dependency: leave the conflicted merge for the task's agent to
                    # resolve and conclude with an ordinary commit (that resolution is the
                    # task's first piece of work, so the base is set before the merge).
                    self._git(checkout, "tag", "-f", "dispatch-base", "HEAD")
                    return commit
                subprocess.run(
                    ["git", "-C", str(checkout), "merge", "--abort"],
                    text=True, capture_output=True, check=False,
                )
                detail = (result.stderr or result.stdout).strip().splitlines()
                raise RuntimeError("dependency merge conflict" if unmerged else
                                   f"dependency merge failed: {detail[-1] if detail else 'git merge error'}")
        # Set after dependency merges: the task must add its own commits on top.
        self._git(checkout, "tag", "-f", "dispatch-base", "HEAD")
        return None

    def launch(self, task: dict[str, Any], claim: dict[str, Any]) -> str:
        cwd = self._checkout({**task, "task_id": claim["task_id"]})
        text = str(task["text"])
        launch_state = "clean" if _dispatch_workspace._checkout_is_clean(cwd) else "dirty"
        if conflict := self.conflicts.pop(str(claim["task_id"]), None):
            # A fresh checkout was clean before applying this dependency. Its staged
            # changes are safe to include while concluding this exact merge.
            launch_state = "merge " + self._git(cwd, "rev-parse", "--verify", "MERGE_HEAD")
            text = (f"This checkout is in the middle of merging dependency commit {conflict} and has "
                    "conflicts (see `git status`). First resolve every conflict so the changes of both "
                    "sides are kept, run the tests, then `git add` the files and `git commit` to "
                    "conclude the merge. Then do the task below.\n\n" + text)
        # Bind the durable record to this job so a restart can verify it at settlement.
        self._git(cwd, "config", "--local", "dispatch.launch-state",
                  f"{local_job_id(claim['claim_token'])} {launch_state}")
        command = [sys.executable, "-m", "lazytools.code_bridge", "run", "--cwd", str(cwd),
                   "--root", str(cwd),
                   "--task", text, "--tier", task.get("tier") or "thinking",
                   "--where", claim["effective_placement"], "--task-id", claim["task_id"],
                   "--claim-token", claim["claim_token"], "--detach", "--wait-for-slot",
                   # Tasks come from a reviewed, promoted plan; the brief shape gate does not apply.
                   "--no-brief-check"]
        # Pin the claimed engine so quota routing only picks a model within it;
        # another engine would fail the claim's engine check.
        engine_family = claim.get("engine_family")
        if engine_family:
            command.extend(("--engine", "claude" if engine_family == "claude_code" else str(engine_family)))
        # A slot fallback can choose a later rung with a different quota window.
        if model := claim.get("model"):
            command.extend(("--model", str(model)))
        if effort := claim.get("effort"):
            command.extend(("--effort", str(effort)))
        if max_turns := task.get("max_turns"):
            command.extend(("--max-turns", str(max_turns)))
        # Every attempt runs in a named conversation, so a retry can wake the same agent.
        session = str(task.get("resume_session") or f"dispatch-attempt-{claim.get('attempt', 1)}")
        if task.get("resume_native_id") and engine_family:
            from lazybridge.engines.sessions import default_session_registry

            # Point the alias at the failed attempt's conversation (also one that ran without an alias).
            default_session_registry().bind("claude" if engine_family == "claude_code" else str(engine_family),
                                            cwd, session, str(task["resume_native_id"]))
        command.extend(("--session", session))
        if self.db:
            command.extend(("--db", self.db))
        if self.registry_db:
            command.extend(("--registry-db", self.registry_db))
        if self.launch_mode:
            command.extend(("--launch-mode", self.launch_mode))
        if task.get("requested_profile"):
            command.extend(("--profile", task["requested_profile"]))
        if task.get("requested_network") is not None:
            command.extend(("--network", "on" if task["requested_network"] else "off"))
        env = {**os.environ, "LAZYTOOLS_CODE_BRIDGE_TASK_PRINCIPAL": self.principal.model_dump_json()}
        if (task.get("attempt_continuation") or {}).get("check_failures"):
            # Even 60 lines of test output can exceed Windows' command-line limit.
            # The detached launcher snapshots an @brief before starting the child.
            with tempfile.TemporaryDirectory(prefix="dispatch-check-") as directory:
                brief = Path(directory) / "repair.md"
                brief.write_text(text, encoding="utf-8")
                command[command.index("--task") + 1] = f"@{brief}"
                result = subprocess.run(command, text=True, capture_output=True, check=False, env=env)
        else:
            result = subprocess.run(command, text=True, capture_output=True, check=False, env=env)
        if result.returncode:
            raise RuntimeError((result.stderr or result.stdout).strip() or f"bridge exited {result.returncode}")
        candidates = [line.strip() for line in result.stdout.splitlines() if len(line.strip()) == 32]
        if not candidates:
            raise RuntimeError("bridge did not return a job id")
        return candidates[-1]

    def pending(self) -> list[dict[str, Any]]:
        """Pending approval tickets, read through the same function `wait-any` uses."""
        from lazybridge.ext.approval import ticket_gist

        from lazytools.code_bridge import cli  # deferred: cli imports the dispatcher

        args = argparse.Namespace(db=self.db, registry_db=Path(self.registry_db) if self.registry_db else None)
        return [{"approval_id": ticket.approval_id, "job_id": _registry.job_ref(ticket),
                 "gist": ticket_gist(ticket.prompt), **cli._request_detail(ticket.prompt)}
                for ticket in cli._pending_tickets(args, cli._ticket_job_store(args))]

    def rejected_ticket_reason(self, job: dict[str, Any]) -> str:
        """Read terminal ticket decisions even if the dispatcher never saw them pending."""
        job_id = str(job["job_id"])
        with _store.build_store(Path(self.db) if self.db else None) as store:
            if ticket_ids := job.get("registry_ticket_ids"):
                path = _registry.isolated_path(Path(self.db) if self.db else None,
                                               Path(self.registry_db) if self.registry_db else None)
                registry = _registry.Registry.for_job(store, job_id, path)
                tickets = [registry.inspect(ticket_id) for ticket_id in ticket_ids]
            else:
                queue = _store.build_approval_queue(store)
                tickets = [
                    queue.get_ticket(key.removeprefix(_store.APPROVAL_PREFIX))
                    for key, raw in store.items(prefix=_store.APPROVAL_PREFIX)
                    if isinstance(raw, dict) and raw.get("task_id") == job_id and raw.get("status") == "rejected"
                ]
            reasons = (
                (ticket.decision.reason if ticket.decision else ticket.reason) or "ticket rejected without a reason"
                for ticket in tickets
                if ticket is not None and ticket.status == "rejected" and ticket.actor != "bridge-cleanup"
                and _registry.job_ref(ticket) == job_id
            )
            return "\n".join(dict.fromkeys(reasons))

    def cancel(self, job_ref: str, *, stale_before: float | None = None) -> bool:
        command = [sys.executable, "-m", "lazytools.code_bridge", "cancel", job_ref]
        if stale_before is not None:
            from lazytools.code_bridge._dispatch import STALE_HEARTBEAT

            command.extend(("--stale-before", str(stale_before), "--reason", STALE_HEARTBEAT))
        if self.db:
            command.extend(("--db", self.db))
        if self.registry_db:
            command.extend(("--registry-db", self.registry_db))
        return subprocess.run(command, text=True, capture_output=True, check=False).returncode == 0

    def job(self, job_ref: str) -> dict[str, Any] | None:
        from lazytools.code_bridge import cli

        db_path = Path(self.db) if self.db else None
        with _store.build_store(db_path) as store:
            job = _jobs.find_job(store, _store.build_job_registry(store), job_ref)
        if job is not None:
            return job
        pid = cli._detached_pid(db_path, job_ref)
        if pid is not None:
            return {"job_id": job_ref, "pid": pid, "status": "starting"}
        return None

    def find(self, task_id: str, attempt: int) -> dict[str, Any] | None:
        store = _store.build_store(Path(self.db) if self.db else None)
        return next((job for job in _jobs.list_jobs(store, all_jobs=True)
                     if job.get("task_id") == task_id and job.get("task_attempt") == attempt), None)

    def independent_review(self, cwd: Path, writer_job: str, author: str, base: str, head: str,
                           pr_url: str) -> dict[str, str]:
        """Run the opposite engine over the PR change at ``base...head`` and comment on it."""
        reviewer = _review_choice.opposite_engine(author)
        if reviewer not in _installed.installed_engines():
            return {"status": "unavailable", "reviewer": reviewer,
                    "detail": f"opposite engine unavailable: {reviewer}"}
        commits = self._git(cwd, "log", "--format=%H %s", f"{base}...{head}", "--right-only")
        prompt = (f"Read-only independent review of the full PR change from base {base} to head {head}. "
                  f"Review `git diff {base}...{head}`.\nCommits in this range:\n{commits}\n\n"
                  "Report specific findings and include exactly one line `verdict: no-blocking` or "
                  "`verdict: blocking`.")
        with tempfile.TemporaryDirectory(prefix="dispatch-review-") as directory:
            review_cwd = Path(directory) / "repo"
            shutil.copytree(cwd, review_cwd, symlinks=True)
            command = [sys.executable, "-m", "lazytools.code_bridge", "run", "--cwd", str(review_cwd),
                       "--root", str(review_cwd), "--where", "local", "--tier", "thinking", "--json",
                       "--wait-for-slot", "--task", prompt, "--review-of", writer_job, "--profile", "review",
                       "--intentional-review", "--engine", reviewer]
            if self.db:
                command.extend(("--db", self.db))
            if self.registry_db:
                command.extend(("--registry-db", self.registry_db))
            try:
                result = self._run_review_command(command)
            except subprocess.TimeoutExpired:
                return {"status": "unavailable", "reviewer": reviewer, "detail": "review timed out"}
            # Result files normally live below the job cwd. Preserve their text
            # before the disposable review copy is removed.
            for line in reversed(result.stdout.splitlines()):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("event") == "result" and record.get("result_path"):
                    path = Path(str(record["result_path"]))
                    if path.is_file():
                        record["result"] = path.read_text(encoding="utf-8")
                        record["result_path"] = None
                        old = line
                        result.stdout = result.stdout.replace(old, json.dumps(record), 1)
                    break
        records: list[dict[str, Any]] = []
        for line in result.stdout.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
        terminal: dict[str, Any] = next((row for row in reversed(records) if row.get("event") == "result"), {})
        if result.returncode or terminal.get("status") != "done":
            detail = str(terminal.get("error") or result.stderr or result.stdout).strip()
            code = str(terminal.get("error_code") or terminal.get("failure_class") or "").casefold()
            unavailable = code in {
                "auth", "authentication", "unauthorized", "quota", "rate_limit", "usage_limit", "budget",
            }
            if unavailable:
                return {"status": "unavailable", "reviewer": reviewer, "detail": detail[:500]}
            raise RuntimeError(detail or "independent review failed")
        review_path = terminal.get("result_path")
        text = Path(str(review_path)).read_text(encoding="utf-8") if review_path else str(terminal.get("result") or "")
        outcome = review_verdict(text)
        body = "\n".join(line for line in text.splitlines() if not re.match(r"(?i)^verdict:", line)).strip()
        comment = _cloud_land.build_review_comment(author=author, reviewer=reviewer, verdict=outcome,
                                                   head=head, body=body)
        repo = _cloud.repo_slug(cwd)
        try:
            number = int(pr_url.rstrip("/").rsplit("/", 1)[1])
        except (ValueError, IndexError) as exc:
            raise RuntimeError(f"cannot identify PR number from {pr_url}") from exc
        _gh.pr_comment(repo, number, comment)
        return {"status": "reviewed", "reviewer": reviewer, "verdict": outcome, "body": body}

    def review_base(self, cwd: Path, head: str) -> str:
        """Fetch the PR target tip and return its merge base with the reviewed head."""
        repo = _cloud.repo_slug(cwd)
        target = _gh.default_branch(repo)
        self._git(cwd, "fetch", "--quiet", "origin", f"refs/heads/{target}")
        return self._git(cwd, "merge-base", f"origin/{target}", head)

    # Cloud placement: the existing `run --where cloud` path submits, lands and opens the PR.

    def cloud_free(self, engine_family: str) -> bool:
        """Whether the configured cloud limits ([cloud] concurrency, per provider) leave a place."""
        engine = "claude" if engine_family == "claude_code" else engine_family
        config = _cloud.load_config()
        with _store.build_store(Path(self.db) if self.db else None) as store:
            active = _cloud.active_jobs(store)
        if config.concurrency and len(active) >= config.concurrency:
            return False
        limit = config.provider_concurrency.get(engine)
        return not (limit and sum(job.get("engine") == engine for job in active) >= limit)

    def launch_cloud(self, task: dict[str, Any], claim: dict[str, Any], job_id: str) -> str:
        repo = cloud_repo(self.repo_roots, task)  # checked again: placement may predate the mapping
        family = str(claim["engine_family"])
        brief = str(task["text"])
        if family == "codex" and (attempt := claim.get("attempt")) is not None:
            brief += f"\n\n{_cloud.dispatch_label(claim['task_id'], attempt, job_id)}"
        command = [sys.executable, "-m", "lazytools.code_bridge", "run", "--where", "cloud", "--allow-cloud",
                   "--engine", "claude" if family == "claude_code" else family,
                   "--branch", _cloud.current_branch(repo), "--open-pr", "--land",
                   "--task-id", claim["task_id"], "--job-id", job_id,
                   "--cwd", str(repo), "--root", str(repo), "--task", brief,
                   "--tier", claim.get("tier") or task.get("tier") or "thinking", "--no-brief-check", "--json"]
        if self.db:
            command.extend(("--db", self.db))
        if task.get("requested_network") is not None:
            command.extend(("--network", "on" if task["requested_network"] else "off"))
        env = os.environ.copy()
        if owner := claim.get("dispatcher_owner"):
            env[_task.PRINCIPAL_ENV] = self.principal.model_dump_json()
            env[CLOUD_CLAIM_ENV] = json.dumps([claim["claim_token"], owner["instance_id"]])
        result = subprocess.run(command, text=True, capture_output=True, check=False, env=env)
        if result.returncode:
            try:
                payload = json.loads(result.stdout)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("error_code") == "cloud_at_concurrency_limit":
                raise CloudSlotUnavailable(str(payload["error"]))
            raise RuntimeError((result.stderr or result.stdout).strip() or f"bridge exited {result.returncode}")
        return job_id

    def cloud_job(self, job_ref: str) -> dict[str, Any] | None:
        """Poll a cloud job once and land it when done (as `wait-any` does); return its record."""
        db_path = Path(self.db) if self.db else None
        store = _store.build_store(db_path)
        registry = _store.build_job_registry(store)
        job = _jobs.find_job(store, registry, job_ref)
        if job is None:
            return None
        row = _cloud_land.process_job(store, registry, job, db_path=db_path, poll_interval=CLOUD_POLL_SECONDS,
                                      nonblocking_poll=True)
        job = _jobs.find_job(store, registry, str(job["job_id"])) or job
        if row["action"] in ("land-failed", "skipped"):
            job = {**job, "land_failure": row["detail"]}
        return job

    def retry_cloud_land_on_moved_base(self, job_ref: str) -> dict[str, Any]:
        """Retry a dispatch landing once against the current base."""
        db_path = Path(self.db) if self.db else None
        store = _store.build_store(db_path)
        registry = _store.build_job_registry(store)
        job = _jobs.find_job(store, registry, job_ref)
        if job is None:
            raise _cloud.CloudError(f"cloud job {job_ref} disappeared before its landing retry")
        if job.get("dispatcher_rebase_attempted"):
            return job
        # Providers with apply_job land an already-pushed branch, not a diff
        # applied to the current base (see land_job's provider selection).
        if hasattr(_cloud.provider(str(job["engine"])), "apply_job"):
            return {**job, "land_failure": job.get("land_error")}
        _cloud_land._update_meta(store, job_ref, {"dispatcher_rebase_attempted": True})
        try:
            _cloud_land.land_job(store, registry, job, db_path=db_path, rebase_ok=True)
        except _cloud.CloudError as exc:
            detail = _cloud.redact(str(exc))
            if any(marker in detail.casefold() for marker in ("does not apply", "patch failed")):
                detail = "base moved: diff does not apply"
                _cloud_land._update_meta(store, job_ref, {"land_error": detail})
            return {**(_jobs.find_job(store, registry, job_ref) or job), "land_failure": detail}
        return _jobs.find_job(store, registry, job_ref) or job

    def latest_cloud_job(self, task_id: str, attempt: int | None = None) -> dict[str, Any] | None:
        """Return the newest reusable provider job for a board task.

        Active handles can be reused across attempts. A finished result can
        only settle the attempt recorded on the job.
        """
        with _store.build_store(Path(self.db) if self.db else None) as store:
            registry = _store.build_job_registry(store)
            jobs = [
                job for job in _jobs.list_jobs(store, all_jobs=True)
                if job.get("where") == _cloud.WHERE_CLOUD
                and job.get("task_id") == task_id
                and job.get("cloud_handle")
                and job.get("status") != "interrupted"
                and (job.get("status") != "failed" or job.get("last_poll_error")
                     or _cloud._is_transient_transport_error(str(job.get("error") or "")))
            ]
            for job in sorted(jobs, key=lambda job: float(job.get("created_at") or 0), reverse=True):
                if job.get("status") == "failed":
                    if not _recent_cloud_job(job):
                        continue
                    job = _cloud.resync(store, registry, job)
                elif job.get("status") in ("queued", "running") and not _recent_cloud_job(job):
                    # Verify an otherwise stale active handle before expiring it.
                    job = _cloud.refresh(store, registry, job)
                status = job.get("status")
                if (status in ("queued", "running") or (
                    status in ("done", "partial") and attempt is not None and job.get("task_attempt") == attempt
                )) and _recent_cloud_job(job):
                    return job
            return None

    def reconcile_cloud_submission(self, job: dict[str, Any], task_id: str, attempt: int) -> dict[str, Any]:
        with _store.build_store(Path(self.db) if self.db else None) as store:
            label = _cloud.dispatch_label(task_id, attempt, str(job["job_id"]))
            return _cloud.reconcile_submission(store, _store.build_job_registry(store), job, label)

    def cloud_checkout(self, task_id: str, job: dict[str, Any]) -> Path:
        """A fresh local clone of the landed branch at the pushed commit, for the acceptance checks.

        The clone gets a newly allocated directory in its own namespace, never a path derived
        from the task name, so it cannot coincide with a local task's checkout.
        """
        repo = Path(str(job.get("repo_root") or Path.cwd()))
        safe_project = re.sub(r"[^A-Za-z0-9_.-]+", "-", self.project_id)
        safe_task = re.sub(r"[^A-Za-z0-9_.-]+", "-", task_id.rsplit("/", 1)[-1])
        namespace = (self.worktree_root or repo.parent / "_dispatch") / safe_project / ".cloud-accept"
        namespace.mkdir(parents=True, exist_ok=True)
        checkout = Path(tempfile.mkdtemp(prefix=f"{safe_task}-{job.get('task_attempt') or 0}-", dir=namespace))
        self.cloud_checkouts.add(checkout)
        try:
            self._git(repo, "clone", "--quiet", "--local", "--no-checkout", str(repo), str(checkout))
            self._git(checkout, "remote", "set-url", "origin", self._git(repo, "remote", "get-url", "origin"))
            self._git(checkout, "fetch", "--quiet", "origin", f"refs/heads/{job['landed_branch']}")
            self._git(checkout, "checkout", "--quiet", "--detach", str(job["pushed_sha"]))
        except Exception:
            self.remove_cloud_checkout(checkout)
            raise
        return checkout

    def remove_cloud_checkout(self, checkout: Path) -> None:
        """Delete an acceptance clone; only directories `cloud_checkout` allocated are ever touched."""
        if checkout in self.cloud_checkouts:
            self.cloud_checkouts.discard(checkout)
            for directory, _, files in os.walk(checkout):  # git objects are read-only on Windows
                for name in files:
                    os.chmod(os.path.join(directory, name), stat.S_IREAD | stat.S_IWRITE)
            shutil.rmtree(checkout, ignore_errors=True)

    def prepare_cloud_repair(self, checkout: Path, task: dict[str, Any], job: dict[str, Any]) -> None:
        """Keep the acceptance clone as the local repair checkout for the landed change."""
        repo = cloud_repo(self.repo_roots, task)
        branch = str(task.get("assigned_branch") or job["landed_branch"]).removeprefix("refs/heads/")
        self._git(checkout, "checkout", "--quiet", "-B", branch, str(job["pushed_sha"]))
        self._git(checkout, "config", "dispatch.branch", branch)
        self._git(checkout, "config", "user.name", "lazytools-dispatch")
        self._git(checkout, "config", "user.email", "dispatch@lazytools.invalid")
        self._git(checkout, "remote", "add", "dispatch-source", str(repo))
        base = str(job.get("base_commit") or job["pushed_sha"])
        self._git(checkout, "tag", "-f", "dispatch-base", base)


def cloud_job_id(claim_token: str) -> str:
    """The cloud job id of a claim: known before the submit, so a restart can find the job."""
    return hashlib.sha256(f"dispatch-cloud:{claim_token}".encode()).hexdigest()[:32]


def local_job_id(claim_token: str) -> str:
    """The detached job id is known even before its worker registers."""
    return hashlib.sha256(f"dispatch-local:{claim_token}".encode()).hexdigest()[:32]
