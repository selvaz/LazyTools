"""GitHub state, immutable review evidence, and Git publication."""

import json
import os
import re
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from time import time

from .writer import ConfigurationError, Stop, Transient, authentication_failed, command, rate_limit

REPO = "selvaz/LazyTools"
REMOTE = f"https://github.com/{REPO}.git"
GITHUB_LOGIN = "GitHub CLI authentication failed. Renew the stored login with `gh auth login --hostname github.com`."
REVIEW_MARKER = "<!-- independent-review v1 -->"
EVIDENCE_LIMIT = 180_000
PR_FIELDS = "number,url,state,isDraft,isCrossRepository,headRefName,headRefOid,baseRefName,baseRefOid,mergeable,author"
PATCH_REJECTION = re.compile(
    rb"patch failed:|patch does not apply|corrupt patch|unrecognized input|no valid patches|"
    rb"invalid path|outside repository|does not match index|already exists in index|does not exist in index", re.I
)


def ci_path(path):
    path = path.casefold()
    name = path.rsplit("/", 1)[-1]
    return (path.startswith((".github/", ".circleci/"))
            or name.startswith((".gitlab-ci", "azure-pipelines")) or name == "jenkinsfile")


def sha(value):
    if not re.fullmatch(r"[a-f0-9]{40}", value or ""):
        raise Stop("Expected a complete Git commit SHA")
    return value


def review_text(data):
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise Stop("Review evidence contains a non-UTF-8 path or file") from None


class GitHub:
    def __init__(self, root, gate, *, shell=command, remote=REMOTE, gh="gh", bash="bash", clock=time,
                 writer_engine="codex"):
        self.root, self.gate, self.shell, self.remote = root, gate, shell, remote
        self.gh, self.bash, self.clock = gh, bash, clock
        self.writer_engine = writer_engine

    def git(self, *args, cwd=None, data=b"", allowed=(0,)):
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        result = self.shell([
            "git", "-c", f"core.hooksPath={self.root / 'no-hooks'}", "-c", "core.fsmonitor=false",
            "-c", "core.autocrlf=false", "-c", "credential.helper=!gh auth git-credential", *args,
        ], cwd=cwd or self.root, data=data, env=env)
        if result.returncode and args[0] in {"fetch", "ls-remote", "push"}:
            stderr = result.stderr.decode(errors="replace")
            if authentication_failed(stderr) or ("could not read Username" in stderr and "terminal prompts disabled" in stderr):
                raise ConfigurationError(GITHUB_LOGIN)
        if allowed is not None and result.returncode not in allowed:
            if args[0] == "apply" and PATCH_REJECTION.search(result.stderr):
                raise Stop("Cloud patch could not be applied to the pinned source commit")
            raise Transient(f"Git {args[0]} failed (exit {result.returncode})")
        return result

    @contextmanager
    def objects(self, *commits):
        with TemporaryDirectory(prefix="git-", dir=self.root) as tmp:
            self.git("init", "--bare", "-q", cwd=tmp)
            self.git("fetch", "--quiet", "--no-tags", "--", self.remote, *map(sha, commits), cwd=tmp)
            yield lambda *args, **kw: self.git(*args, cwd=tmp, **kw).stdout

    def remote_head(self, branch):
        ref = f"refs/heads/{branch}"
        self.git("check-ref-format", ref)
        out = self.git("ls-remote", "--refs", "--", self.remote, ref).stdout.split()
        return sha(out[0].decode()) if out else None

    def published(self, base, *, pushed=False):
        head = self.remote_head(base.branch)
        if head == base.expected:
            return None
        if head:
            with self.objects(head) as git:
                if pushed:
                    ancestor = base.expected or base.parent
                    if git("merge-base", ancestor, head).strip().decode() != ancestor:
                        raise Stop(f"Pushed head does not descend from {ancestor}")
                    paths = git("diff", "--no-renames", "--name-only", "-z", ancestor, head, "--").split(b"\0")
                    if any(ci_path(review_text(path)) for path in paths if path):
                        raise Stop("Cloud push touches a CI or workflow path")
                    return head
                parent, _, trailer = git("show", "-s", "--format=%P%n%(trailers:key=Pipeline-Operation,valueonly)", head).partition(b"\n")
                if parent.decode() == base.parent and trailer.decode().strip() == base.operation:
                    return head
        raise Stop(f"Destination branch moved outside operation {base.operation}")

    def publish(self, base, patch):
        with self.objects(base.parent) as git:
            git("read-tree", base.parent)
            git("apply", "--cached", "--whitespace=nowarn", "-", data=patch)
            paths = git("diff", "--cached", "--no-renames", "--name-only", "-z", base.parent, "--").split(b"\0")
            if any(ci_path(review_text(path)) for path in paths if path):
                raise Stop("Cloud patch touches a CI or workflow path")
            tree = git("write-tree").strip().decode()
            if tree == git("rev-parse", f"{base.parent}^{{tree}}").strip().decode():
                raise Stop("Cloud patch produced no tree changes")
            head = sha(git(
                "-c", "user.name=Codex Cloud", "-c", "user.email=codex-cloud@users.noreply.github.com",
                "commit-tree", tree, "-p", base.parent, "-m", "Apply Codex Cloud changes",
                "-m", f"Pipeline-Operation: {base.operation}",
            ).strip().decode())
            ref = f"refs/heads/{base.branch}"
            git("push", f"--force-with-lease={ref}:{base.expected or ''}", "--",
                self.remote, f"{head}:{ref}", allowed=None)
        if pushed := self.published(base):
            return pushed
        raise Transient(f"Push failed for {base.branch}; destination is still unchanged")

    def cli(self, *args, data=b""):
        result = self.shell([self.gh, *args], cwd=self.root, data=data)
        if result.returncode:
            output = (result.stderr + b"\n" + result.stdout).decode(errors="replace")
            if result.returncode == 4 or authentication_failed(output):
                raise ConfigurationError(GITHUB_LOGIN)
            if limited := rate_limit(output, self.clock()):
                raise limited
            raise Transient(f"GitHub {' '.join(args[:2])} failed (exit {result.returncode})")
        try:
            return json.loads(result.stdout) if result.stdout.strip() else None
        except ValueError:
            raise Transient(f"GitHub {args[0]} returned malformed JSON") from None

    def api(self, endpoint="", *args, data=b""):
        return self.cli("api", f"repos/{REPO}{endpoint}", *args, data=data)

    def pages(self, endpoint, key=None):
        pages = self.api(endpoint, "--paginate", "--slurp")
        return [item for page in pages for item in (page[key] if key else page)]

    def default_branch(self):
        return self.api()["default_branch"]

    def pr(self, number):
        pr = self.cli("pr", "view", str(number), "-R", REPO, "--json", PR_FIELDS)
        if pr["isCrossRepository"]:
            raise Stop("Expected a same-repository pull request")
        return pr

    def open_draft(self, branch, head, target, title):
        prs = self.pages(f"/pulls?state=all&head=selvaz:{branch}")
        if not prs:
            try:
                created = self.api("/pulls", "--method", "POST", "--input", "-", data=json.dumps({
                    "title": title, "head": branch, "base": target, "draft": True, "body": f"writer: {self.writer_engine}",
                }).encode())
            except Transient:
                prs = self.pages(f"/pulls?state=all&head=selvaz:{branch}")
                if not prs:
                    raise
            else:
                prs = [created]
        if len(prs) != 1:
            raise Stop(f"Expected one PR for {branch}, found {len(prs)}")
        pr = self.pr(prs[0]["number"])
        if pr["state"] != "OPEN" or not pr["isDraft"] or pr["headRefOid"] != head or pr["baseRefName"] != target:
            raise Stop("Existing PR is not the expected open draft for the published head")
        return pr

    def pinned_pr(self, number, item):
        pr = self.pr(number)
        if pr["state"] != "OPEN" or pr["headRefOid"] != item["headRefOid"]:
            raise Stop(f"PR #{number} changed after its head was pinned")
        return pr

    def ci(self, head):
        """Read GitHub's combined rollup for this immutable commit."""
        head = sha(head)
        query = """
        query($head: GitObjectID!, $endCursor: String) {
          repository(owner:"selvaz", name:"LazyTools") {
            object(oid:$head) { ... on Commit {
              oid
              statusCheckRollup { contexts(first:100, after:$endCursor) {
                nodes {
                  ... on CheckRun { name status conclusion summary title }
                  ... on StatusContext { context state description }
                }
                pageInfo { hasNextPage endCursor }
              } }
            } }
          }
        }
        """
        pages = self.cli("api", "graphql", "--paginate", "--slurp", "-f", f"query={query}", "-f", f"head={head}")
        checks = []
        for page in pages:
            commit = page["data"]["repository"]["object"]
            if not commit or commit["oid"] != head:
                raise Stop("GitHub CI evidence did not match the pinned commit")
            rollup = commit["statusCheckRollup"]
            for job in rollup["contexts"]["nodes"] if rollup else ():
                if "status" in job:
                    name = job["name"]
                    state = job["conclusion"] if job["status"] == "COMPLETED" else "PENDING"
                    summary = job.get("summary") or job.get("title")
                else:
                    name, state, summary = job["context"], job["state"], job.get("description")
                checks.append({"name": name, "state": state or "PENDING", "summary": summary or ""})
        return checks

    def evidence(self, pr):
        head, base = sha(pr["headRefOid"]), sha(pr["baseRefOid"])
        with self.objects(head, base) as git:
            fork = sha(git("merge-base", base, head).strip().decode())
            args = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", fork, head)
            patch = git(*args, "--")
            size = len(patch)
            if not patch or size > EVIDENCE_LIMIT:
                raise Stop(f"Review diff is empty or exceeds {EVIDENCE_LIMIT} bytes")
            if re.search(rb"^(?:Binary files .* differ|GIT binary patch)$", patch, re.M):
                raise Stop("Review evidence contains a binary change without full text")
            files = {}
            for raw in git(*args, "--name-only", "-z", "--").split(b"\0")[:-1]:
                path = review_text(raw)
                rows = git("--literal-pathspecs", "ls-tree", "-z", head, "--", path)
                if not rows:
                    rows = git("--literal-pathspecs", "ls-tree", "-z", fork, "--", path)
                mode, kind, oid = rows.split(b"\t", 1)[0].decode().split()
                if kind != "blob" or mode not in {"100644", "100755"}:
                    raise Stop("A changed path is a symlink, submodule or non-regular file")
                size += len(raw) + int(git("cat-file", "-s", oid))
                if size > EVIDENCE_LIMIT:
                    raise Stop(f"Review diff and full changed files exceed {EVIDENCE_LIMIT} bytes")
                files[path] = review_text(git("cat-file", "blob", oid))
            return review_text(patch), files

    def comments(self, number):
        return self.pages(f"/issues/{number}/comments")

    def login(self):
        return self.cli("api", "user")["login"]

    def post(self, number, body):
        login = self.login()
        existing = [c["id"] for c in self.comments(number)
                    if c["user"]["login"] == login and c["body"] == body]
        if existing:
            return max(existing)
        return self.api(f"/issues/{number}/comments", "--method", "POST", "--input", "-",
                        data=json.dumps({"body": body}).encode())["id"]

    def gate_accepts(self, number, head, comment_id):
        # The versioned owner gate's preview is read-only and exits 2.
        if self.gate is None or not self.gate.is_file():
            raise ConfigurationError("The configured safe_merge.sh is missing")
        result = self.shell([self.bash, self.gate.as_posix(), "LazyTools", str(number)], cwd=self.root)
        stdout = result.stdout.decode(errors="replace")
        summary = re.findall(r"^== \d+ item\(s\); review gate: .+$", stdout, re.M)
        if (result.returncode != 2 or not summary) and authentication_failed(
            stdout + "\n" + result.stderr.decode(errors="replace")
        ):
            raise ConfigurationError(GITHUB_LOGIN)
        if result.returncode != 2:
            raise Transient(f"Merge gate preview failed (exit {result.returncode})")
        if not summary:
            raise Transient("Merge gate preview did not report a verdict")
        return bool(re.fullmatch(
            rf"== \d+ item\(s\); review gate: PASS: .*: no-blocking "
            rf"\(comment {int(comment_id)} by [^,\r\n]+, head {sha(head)[:12]}\)\s*", summary[-1]
        ))


def write_evidence(root, files):
    """Materialize regular UTF-8 blobs only, with no executable content or Git settings."""
    for path, content in files.items():
        parts = path.split("/")
        if any(not part or part in {".", ".."} or
               part.endswith((".", " ")) or
               re.search(r'[\\:<>"|?*\x00-\x1f]', part) for part in parts):
            raise Stop("Changed file path cannot be safely materialized")
        target = root.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))
