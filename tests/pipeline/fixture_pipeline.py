"""Independent fake provider records and real Git for the subprocess tests."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from lazybridge import PlanPaused, Store
from lazybridge.testing import MockAgent

from lazytools.pipeline import run, writer
from lazytools.pipeline.github_adapter import GitHub
from lazytools.pipeline.pipeline import Workflow, land_plan, operation, produce_plan, send_key
from lazytools.pipeline.reviewers import Reviewer
from lazytools.pipeline.run import invoke
from lazytools.pipeline.writer import CodexCloud, command

BASE_TIME = 1_800_000_000
BRANCH = "codex/pipeline-v1-fixture"
FINDING = {"severity": "blocking", "file": "note.txt", "line": 1, "message": "Address the regression."}
CI_SUMMARY = "Assertion failed in note.txt"
PLANTED_TOKEN = "ghp_" + "Synthetic012" * 3
PLANTED_PATH = r"C:\Users\someone\x"


def report(findings=()):
    return json.dumps({"findings": list(findings)})


def workdir(root, mode):
    return root / ".runs" / mode / "selvaz" / "LazyTools" / ("fixture" if mode == "produce" else "17")


def git(cwd, *args):
    return subprocess.check_output(["git", "-C", str(cwd), *args], stderr=subprocess.DEVNULL).decode().strip()


def init(root):
    git(root, "init", "--bare", "remote.git")
    git(root, "init", "-b", "main", "seed")
    seed = root / "seed"
    (seed / "note.txt").write_bytes(b"initial\n")
    git(seed, "add", "note.txt")
    git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "Seed")
    git(root / "remote.git", "fetch", str(seed), "refs/heads/main:refs/heads/main")
    (root / "preview.sh").touch()


def wait_at(root, wanted, point):
    if wanted == point:
        (root / "reached").write_text(point)
        time.sleep(120)


class FaultStore(Store):
    def __init__(self, path, root, fault):
        super().__init__(db=str(path))
        self.root, self.fault = root, fault

    def compare_and_swap(self, key, expected, new, **kwargs):
        if self.fault == "race-cas" and key.startswith("send:") and expected is None:
            (self.root / f"cas-{os.getpid()}").touch()
            deadline = time.monotonic() + 30
            while len(list(self.root.glob("cas-*"))) < 2:
                if time.monotonic() > deadline:
                    raise AssertionError("The contender never reached the actual CAS")
                time.sleep(.025)
        ok = super().compare_and_swap(key, expected, new, **kwargs)
        if ok and key.startswith("send:"):
            wait_at(self.root, self.fault, new["state"])
        return ok


class Services:
    def __init__(self, root, scenario, fault, now):
        self.root, self.scenario, self.fault, self.now = root, scenario, fault, now
        self.remote = root / "remote.git"

    def read(self, key, default=None):
        path = self.root / key
        return json.loads(path.read_text()) if path.exists() else default

    def write(self, key, value):
        (self.root / key).write_text(json.dumps(value))

    def append(self, key, value):
        with (self.root / key).open("a") as out:
            out.write(json.dumps(value) + "\n")
            out.flush()
            os.fsync(out.fileno())

    def head(self, branch):
        return git(self.remote, "rev-parse", f"refs/heads/{branch}")

    def shell(self, args, **kw):
        def reply(out=b"", code=0, err=b""):
            return subprocess.CompletedProcess(args, code, out, err)

        def data(out):
            return reply(json.dumps(out).encode())

        if args[0] == "git":
            if self.scenario == "git-error" and "ls-remote" in args:
                self.append("git-failures", self.now)
                return reply(code=128)
            result = command(args, **kw)
            if "push" in args and result.returncode == 0:
                wait_at(self.root, self.fault, "push")
            return result
        if args[0] == "codex-fixture":
            action, *rest = args[2:]
            if action == "exec":
                with (self.root / "sends").open("a+") as trace:
                    trace.seek(0)
                    index = len(trace.readlines()) + 1
                task = f"task_fake_{index}"
                prompt = kw["data"].decode()
                parent = re.search(r" at ([a-f0-9]{40})\.", prompt)[1]
                self.append("sends", {"id": task, "title": f"Rewritten title {index}", "parent": parent,
                                      "prompt": prompt})
                self.write(task, parent)
                wait_at(self.root, self.fault, "cloud")
                if self.scenario == "send429":
                    with Store(db=str(workdir(self.root, "produce") / "state.sqlite")) as ledger:
                        assert ledger.read("send:fixture:0")["state"] == "claimed"
                    return reply(code=1, err=b"HTTP 429\nRetry-After: 240")
                return reply(f"https://chatgpt.com/codex/tasks/{task}\n".encode())
            self.append("reads", {"action": action, "id": rest[0], "now": self.now})
            if action == "status":
                if self.scenario == "codex-login-expired":
                    return reply(code=1, err=b"HTTP 401: access token has expired")
                if self.scenario == "rate":
                    return reply(code=1, err=b"HTTP 429\nRetry-After: 240")
                if self.scenario == "quota":
                    reset = BASE_TIME + 30_000
                    return reply(code=1, err=f"Quota exhausted\nx-ratelimit-reset: {reset}".encode())
                if self.scenario == "reset" and self.now < BASE_TIME + 3600:
                    return reply(code=1, err=f"Quota exhausted\nx-ratelimit-reset: {BASE_TIME + 3600}".encode())
                if self.scenario == "pending":
                    return reply(b"[PENDING] working\n", 1)
                if self.scenario == "unknown-status":
                    return reply(b"[MYSTERY] unknown result\n", 1)
                return reply(b"[ERROR] failed\n" if self.scenario == "failed" else b"[READY] done\n")
            if self.scenario == "empty":
                return reply(b"(no changes)\n")
            patch_path = {"github-ci-file": ".github/workflows/test.yml",
                          "other-ci-file": "azure-pipelines-check.yml",
                          "docs-ci-file": "docs/ci/x.md"}.get(self.scenario)
            if patch_path:
                path = patch_path
                patch = f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+fixture\n"
                return reply(patch.encode())
            parent = self.read(rest[0])
            old = git(self.remote, "show", f"{parent}:note.txt")
            if self.scenario == "unappliable":
                old = "wrong base"
            patch = f"diff --git a/note.txt b/note.txt\n--- a/note.txt\n+++ b/note.txt\n@@ -1 +1 @@\n-{old}\n+{rest[0]}\n"
            return reply(patch.encode())

        if args[0] == "gate-fixture":
            item = self.read("pr")
            head = self.head(item["branch"])
            comments = self.read("comments", [])
            comment = comments[-1]["id"] if comments else 0
            if self.scenario == "wrong-gate-head":
                head = "0" * 40
            if self.scenario == "wrong-gate-comment":
                comment += 1
            self.append("gate-reads", {"head": head, "comment": comment})
            status = "REFUSED: fake rejection" if self.scenario == "gate" else (
                f"PASS: claude-local reviewed codex-cloud: no-blocking (comment {comment} by "
                f"selvaz at 2026-01-01T00:00:00Z, head {head[:12]})"
            )
            if self.scenario == "race":
                self.force_new_head(item["branch"])
            if self.scenario == "base-moves":
                self.force_new_head("main")
            return reply(f"== {len(comments)} item(s); review gate: {status}\n== ack token: 1:12345678\n".encode(), 2)

        if args[1:3] == ["pr", "view"]:
            pr = self.read("pr")
            mergeable = {"unknown-merge": "UNKNOWN", "conflict": "CONFLICTING"}.get(self.scenario, "MERGEABLE")
            head = self.head(pr["branch"])
            if (self.scenario in {"stale-correction", "unexpected-correction"}
                and git(self.remote, "show", f"{head}:note.txt") == "task_fake_2"
                and not self.read("correction-head-seen")):
                self.write("correction-head-seen", head)
                head = git(self.remote, "rev-parse", f"{head}^") if self.scenario == "stale-correction" else "f" * 40
            return data(dict(number=17, url="https://example.invalid/pr/17", author={"login": "fixture-author"},
                             state=self.read("pr-state", "OPEN"), isDraft=True, isCrossRepository=False,
                             headRefName=pr["branch"], headRefOid=head,
                             baseRefName="main", baseRefOid=self.head("main"), mergeable=mergeable))
        endpoint = args[2]
        if endpoint == "user":
            return data({"login": "selvaz"})
        if endpoint == "graphql":
            head = args[-1].removeprefix("head=")
            ci_log = self.root / "ci-reads"
            previous = ci_log.read_text().splitlines() if ci_log.exists() else []
            self.append("ci-reads", head)
            if self.scenario == "ci-quota" or (self.scenario == "ci-pending-then-quota" and previous):
                return reply(code=1, err=b"HTTP 429\nRetry-After: 240")
            red_once = self.scenario in {"red-once", "stale-correction", "unexpected-correction"}
            if self.scenario == "red" or (red_once and git(self.remote, "show", f"{head}:note.txt") == "task_fake_1") or (self.scenario == "red-final" and previous.count(json.dumps(head)) >= 2):
                conclusion = "FAILURE"
            elif self.scenario == "neutral" and git(self.remote, "show", f"{head}:note.txt") == "task_fake_1":
                conclusion = "NEUTRAL"
            else:
                conclusion = "SUCCESS"
            status = "IN_PROGRESS" if self.scenario in {"ci-pending", "ci-pending-then-quota"} else "COMPLETED"
            jobs = [{"name": "integration only", "status": status, "conclusion": conclusion,
                     "summary": f"\n{CI_SUMMARY}\nINTERNAL_SECOND_LINE"}]
            if self.scenario == "ci-pending":
                jobs.append({"name": "other success", "status": "COMPLETED", "conclusion": "SUCCESS"})
            skipped = {"name": "optional", "status": "COMPLETED", "conclusion": "SKIPPED"}
            jobs.append(skipped)
            if self.scenario == "ci-skipped":
                jobs = [skipped]
            if self.scenario == "ci-missing":
                jobs = []
            if self.scenario in {"ci-lone", "ci-late-pending", "ci-late-complete", "ci-renamed"}:
                jobs = jobs[:1]
                if self.scenario == "ci-renamed":
                    jobs[0]["name"] = "replacement check"
                if self.scenario.startswith("ci-late"):
                    pending = self.scenario == "ci-late-pending"
                    jobs.append({"name": "registered later", "status": "IN_PROGRESS" if pending else "COMPLETED",
                                 "conclusion": None if pending else "SUCCESS"})
            oid = "0" * 40 if self.scenario == "wrong-ci-oid" else head
            commit = {"oid": oid, "statusCheckRollup": {"contexts": {"nodes": jobs}}}
            return data([{"data": {"repository": {"object": commit}}}])
        if "comments" in endpoint:
            items = self.read("comments", [])
            if "POST" not in args:
                return data([items])
            items.append(dict(id=len(items) + 71, user={"login": "selvaz"}, body=json.loads(kw["data"])["body"]))
            self.write("comments", items)
            wait_at(self.root, self.fault, "comment")
            return data(items[-1])
        if "/pulls?" in endpoint:
            return data([[{"number": 17}] if self.read("pr") else []])
        if "POST" in args and endpoint.endswith("/pulls"):
            if self.read("pr"):
                raise AssertionError("Created a duplicate PR")
            self.append("pr-effects", json.loads(kw["data"]))
            self.write("pr", {"branch": json.loads(kw["data"])["head"]})
            wait_at(self.root, self.fault, "pr")
            return data({"number": 17})
        if endpoint == "repos/selvaz/LazyTools":
            if self.scenario == "gh-error":
                self.append("gh-failures", self.now)
                return reply(code=1, err=b"HTTP 502")
            return data({"default_branch": "main"})
        raise AssertionError(args)

    def force_new_head(self, branch):
        head = self.head(branch)
        tree = git(self.remote, "rev-parse", f"{head}^{{tree}}")
        new = git(self.remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit-tree", tree, "-p", head, "-m", "External push")
        git(self.remote, "update-ref", f"refs/heads/{branch}", new)


def install_mutation():
    defect = os.getenv("PIPELINE_MUTATION")
    if defect == "resubmit":
        real_send = Workflow.send

        def forget_claim(self, data):
            key = send_key(data)
            record = self.store.read(key)
            if record and record["state"] == "claimed":
                self.store.delete(key)
            return real_send(self, data)

        forget_claim.__name__ = real_send.__name__
        Workflow.send = forget_claim
    elif defect == "ignore-429":
        writer.rate_limit = lambda text, now: None
    elif defect == "skip-gate":
        GitHub.gate_accepts = lambda *args: True
    elif defect == "early-green":
        def first_success(self, head):
            assert any(check["state"] == "SUCCESS" for check in self.github.ci(head))
            return None

        Workflow.ci = first_success


def worker(root, mode, scenario, fault, now):
    if mode.startswith("decide-"):
        args = ["--sent", "task_fake_1"] if mode == "decide-sent" else ["--not-sent"]
        return run.main(["decide", "fixture", "--workspace", str(root), *args])
    direct = mode == "claim-only"
    mode = "produce" if direct else mode
    work = workdir(root, mode)
    work.mkdir(parents=True, exist_ok=True)
    svc = Services(root, scenario, fault, now)

    def clock():
        return now

    github = GitHub(work, root / "preview.sh", "selvaz/LazyTools", shell=svc.shell, remote=str(svc.remote), bash="gate-fixture", clock=clock)
    install_mutation()
    with FaultStore(work / "state.sqlite", root, fault) as store:
        flow = Workflow(
            github, CodexCloud("codex-fixture", "env", github.repository, github, clock, svc.shell), store, clock
        )
        if direct:
            data = dict(run="fixture", round=0, brief="Change note.txt.",
                        base=operation("fixture", 0, "main", svc.head("main"), BRANCH, None))
            try:
                run.emit("sent", receipt=flow.send(data)["receipt"])
            except PlanPaused:
                run.emit("waiting")
                return 2
            return 0
        if mode == "produce":
            return invoke(produce_plan(flow, "fixture", "A tiny change", "Change note.txt."), store, {"run": "fixture"})

        def review_response(env):
            svc.append("review-turns", env.task)
            wait_at(root, fault, "review")
            if scenario == "blocking" or (scenario == "block-once" and
                   git(svc.remote, "show", f"{svc.head(BRANCH)}:note.txt") == "task_fake_1"):
                return report([FINDING])
            return {
                "missing": "No blockers.",
                "invalid": report([{**FINDING, "severity": "critical"}]),
                "unknown-file": report([{**FINDING, "file": "unchanged.txt"}]),
                "private-nit": report([{**FINDING, "severity": "nit",
                    "message": f"Remove {PLANTED_TOKEN} and {PLANTED_PATH}. Contact dev@example.test."}]),
                "nit": report([{**FINDING, "severity": "nit", "message": r"Use x: int and escape \n."}]),
            }.get(scenario, report())

        def factory(provider, cwd, registry, alias):
            if registry.resolve(provider, cwd, alias) is None:
                registry.bind(provider, cwd, alias, "fixture-session")
            return MockAgent(responses=review_response, name="fake_reviewer")

        review = Reviewer("claude", work, github, clock, factory)
        return invoke(land_plan(flow, 17, review), store, {"pr": 17})


if __name__ == "__main__":
    raise SystemExit(worker(Path(sys.argv[1]), *sys.argv[2:5], int(sys.argv[5])))
