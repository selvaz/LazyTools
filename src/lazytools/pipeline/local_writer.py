"""Publish committed work from a detached local code-bridge job."""

import json
import re
import sqlite3
import sys
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from time import time
from typing import Any

from lazybridge import Store

from .github_adapter import GitHub, ci_path, review_text, sha
from .writer import Base, ConfigurationError, NotSent, Published, Stop, Transient, command, rate_limit

JOB_ID = r"[a-f0-9]{32}"
ACTIVE = {"queued", "running", "awaiting_approval", "checkpoint"}


def read_job(db: Path, receipt: str) -> dict[str, Any] | None:
    from lazytools.code_bridge import _jobs, _store

    try:
        with _store.build_store(db) as store:
            return _jobs.find_job(store, _store.build_job_registry(store), receipt)
    except sqlite3.OperationalError:
        raise Transient("Could not read the code-bridge job store") from None


class LocalWriter:
    def __init__(
        self, repo_root: Path, engine: str, github: GitHub, store: Store, db: Path,
        *, model=None, effort=None, tier=None, strict=False, launch=command, job=read_job, clock=time, env=None,
    ):
        self.env = env
        self.repo_root = repo_root
        self.engine = engine
        self.github = github
        self.store = store
        self.db = db
        self.launch = launch
        self.job = job
        self.clock = clock
        self.routing = {"model": model, "effort": effort, "tier": tier, "strict": strict}

    def _check_destination(self, branch: str) -> None:
        if branch == self.github.default_branch():
            raise Stop(f"Refusing to push the default branch {branch}")

    def _prefix(self, base: Base) -> str:
        if not re.fullmatch(r"[a-f0-9]{32}", base.operation):
            raise Stop("Invalid local writer operation ID")
        return f"local-{base.operation}-"

    def _prepare(self, brief: str, base: Base) -> tuple[str, Path]:
        parent = sha(base.parent)
        self._check_destination(base.branch)
        git = self.github.git
        git("check-ref-format", f"refs/heads/{base.branch}")
        git("rev-parse", "--show-toplevel", cwd=self.repo_root)
        checkout = Path(mkdtemp(prefix=self._prefix(base), dir=self.github.root))
        git("init", "--quiet", cwd=checkout)
        git("remote", "add", "origin", self.github.remote, cwd=checkout)
        # A local checkout may not have the latest default or PR head yet.
        fetched = git("fetch", "--no-tags", "--", str(self.repo_root), parent, cwd=checkout, allowed=None)
        if fetched.returncode:
            git("fetch", "--no-tags", "--", self.github.remote, parent, cwd=checkout)
        git("switch", "--create", base.branch, parent, cwd=checkout)
        prompt = (
            f"## Goal\n\nWork on {base.branch} starting at {parent}. Verify the initial HEAD before editing.\n\n"
            f"{brief}\n\n## Constraints\n\nCommit the requested changes on {base.branch}. "
            "The pipeline publishes the branch and checks GitHub CI. Do not push or merge. "
            "Use only public information. Do not edit CI or workflow files.\n"
        )
        return prompt, checkout

    def submit(self, brief: str, base: Base) -> str:
        # Failures here happen before any launch, so the send stays resumable.
        try:
            prompt, checkout = self._prepare(brief, base)
        except (Stop, Transient) as error:
            raise NotSent(error) from None
        except Exception as error:
            raise NotSent(Transient(f"Local writer setup failed ({type(error).__name__})")) from None
        # Read the brief through the bridge's @file path to avoid OS argument length limits.
        # The detached launcher snapshots it before returning.
        with TemporaryDirectory(prefix="local-brief-", dir=self.github.root) as tmp:
            task = Path(tmp) / "brief.md"
            task.write_text(prompt, encoding="utf-8")
            try:
                argv = [
                    sys.executable, "-m", "lazytools.code_bridge", "run",
                    "--where", "local", "--engine", self.engine, "--detach", "--json",
                    "--launch-mode", "auto", "--wait-for-slot", "--no-freshness-check",
                    "--cwd", str(checkout), "--root", str(checkout), "--db", str(self.db),
                    "--task", "@" + str(task),
                ]
                for key in ("model", "effort", "tier"):
                    if self.routing[key]:
                        argv += [f"--{key}", self.routing[key]]
                if self.routing["strict"]:
                    argv += ["--strict"]
                result = self.launch(argv, cwd=self.github.root, **({"env": self.env} if self.env is not None else {}))
            except Transient:
                raise Stop("Local bridge submit outcome unknown after a transport failure") from None
        if result.returncode == 2 and not result.stdout.strip():
            # The bridge refuses with exit 2 before it spawns a job.
            raise NotSent(ConfigurationError(
                "The local code bridge refused to start a job (exit 2). Check the engine, its extra and the launch policy"))
        try:
            receipt = json.loads(result.stdout.splitlines()[0])["job_id"]
            if not isinstance(receipt, str) or not re.fullmatch(JOB_ID, receipt):
                raise ValueError
        except (IndexError, ValueError, KeyError, TypeError):
            raise Stop(f"Local bridge submit returned no valid receipt (exit {result.returncode})") from None
        if result.returncode:
            raise Stop(f"Local bridge submit outcome unknown (exit {result.returncode})")
        return receipt

    def poll(self, receipt: str, base: Base) -> Published | None:
        if not re.fullmatch(JOB_ID, receipt):
            raise Stop("Invalid local bridge receipt")
        job = self.job(self.db, receipt)
        if job is None:
            raise Transient(f"Local bridge job {receipt} is missing from the store")
        status = job["status"]
        if status in ACTIVE:
            return None
        if status in {"failed", "interrupted", "partial"}:
            reason = f"Local bridge job {receipt} ended in {status}"
            if self.store.compare_and_swap(f"local-writer:failure:{receipt}", None, True):
                raise Transient(reason)
            raise Stop(f"{reason} on consecutive polls")
        if status != "done":
            raise Transient(f"Unrecognized local bridge status for {receipt}")

        parent = sha(base.parent)
        if job.get("head_at_start") != parent:
            raise Stop("Local bridge job started at a different commit than the pinned base")
        head = sha(job.get("final_commit"))
        if head == parent:
            raise Stop(f"Local bridge job {receipt} finished with no new commits")
        checkout = Path(job["cwd"]).resolve()
        if checkout.parent != self.github.root or not checkout.name.startswith(self._prefix(base)):
            raise Stop("Local bridge job checkout does not match the pipeline operation")
        ref = f"refs/heads/{base.branch}"
        git = self.github.git
        git("check-ref-format", ref)

        # Publish from a clean Git directory so job-local configuration cannot affect the push.
        with TemporaryDirectory(prefix="local-publish-", dir=self.github.root) as tmp:
            git("init", "--bare", "--quiet", cwd=tmp)
            git("fetch", "--no-tags", "--", str(checkout), ref, cwd=tmp)
            if git("rev-parse", "FETCH_HEAD", cwd=tmp).stdout.strip().decode() != head:
                raise Stop("Local writer branch changed after the bridge job finished")
            if git("merge-base", "--is-ancestor", parent, head, cwd=tmp, allowed=(0, 1)).returncode:
                raise Stop("Local writer branch does not descend from the pinned base")
            if git("rev-list", "--merges", f"{parent}..{head}", cwd=tmp).stdout:
                raise Stop("Local writer branch contains a merge commit")
            paths = git("diff", "--no-renames", "--name-only", "-z", parent, head, "--", cwd=tmp).stdout
            if any(ci_path(review_text(path)) for path in paths.split(b"\0") if path):
                raise Stop("Local writer changes touch a CI or workflow path")
            current = self.github.remote_head(base.branch)
            self._check_destination(base.branch)
            if current == head:
                return Published(base.branch, head)
            if current != base.expected:
                raise Stop(f"Destination branch moved outside operation {base.operation}")
            pushed = git("push", "--no-follow-tags", "--", self.github.remote, f"{head}:{ref}", cwd=tmp, allowed=None)
            if pushed.returncode:
                if limited := rate_limit(pushed.stderr.decode(errors="replace"), self.clock()):
                    raise limited
                raise Transient(f"Push failed for {base.branch} (exit {pushed.returncode})")
        return Published(base.branch, head)
