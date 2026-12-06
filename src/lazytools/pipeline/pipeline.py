"""Two checkpointed Plans. The lead owns the merge."""

import inspect
import json
import re
from dataclasses import asdict
from hashlib import sha256
from time import time

from lazybridge import Agent, Plan, PlanPaused, Step, when
from lazybridge._process_owner import current_owner_fields, owner_is_alive

from .github_adapter import REVIEW_MARKER, sha
from .reviewers import findings_text, redact_private, review_comment, saved_findings
from .writer import Base, ConfigurationError, NotSent, RateLimited, Stop, Transient, Writer

MAX_FIXES = 2
WRITER_DEADLINE = 3 * 3600
QUOTA_WINDOW = 6 * 3600
CI_WINDOW = 3 * 3600
CI_STABILITY = 30
RETRY_DELAYS = (15, 30, 60)


class UnknownOutcome(Stop):
    """Only an explicit lead decision can release this send."""


def send_key(data):
    return f"send:{data['run']}:{data['round']}"


def require_mergeable(pr):
    if pr["mergeable"] == "UNKNOWN":
        raise PlanPaused("Waiting for GitHub mergeability on the pinned head")
    if pr["mergeable"] != "MERGEABLE":
        raise Stop("GitHub reports a merge conflict on the pinned head")


def ci_line(raw, limit):
    line = next((line.strip() for line in raw.splitlines() if line.strip()), "")
    line = "".join(char for char in line if char.isprintable())
    if redact_private(line) != line:
        return "[redacted]"
    return line[:limit]


def ci_failures(checks):
    failed = [check for check in checks if check["state"] not in {"SUCCESS", "SKIPPED"}]
    if not failed:
        return None
    return {
        "failed_checks": [
            {"name": ci_line(check["name"], 180), "state": ci_line(check["state"], 40),
             "summary": ci_line(check["summary"], 300) or "No summary supplied by GitHub"}
            for check in failed[:12]
        ],
        "omitted": max(0, len(failed) - 12),
    }


def can_decide(record):
    return record and (record["state"] == "unknown" or
                       (record["state"] == "claimed" and owner_is_alive(record) is False))


def decide_send(store, key, receipt, by, now):
    old = store.read(key)
    if not can_decide(old):
        raise Stop("No unknown outcome or inactive claim for this round")
    decision = {"by": by, "at": now, "choice": "sent" if receipt else "not-sent", "receipt": receipt}
    new = {**old, "state": decision["choice"], "receipt": receipt,
           "decisions": [*old.get("decisions", []), decision]}
    if not store.compare_and_swap(key, old, new):
        raise Stop("Send record changed while recording the decision")
    return decision


class Workflow:
    def __init__(
        self, github, writer: Writer, store, clock=time, *,
        writer_deadline=WRITER_DEADLINE, writer_label="Cloud task",
    ):
        self.github, self.writer, self.store, self.clock = github, writer, store, clock
        self.writer_deadline = writer_deadline
        self.writer_label = writer_label

    def send(self, data):
        key = send_key(data)
        while True:
            record = self.store.read(key)
            if record and record["state"] in {"sent", "result"}:
                return {**data, "base": record["base"], "receipt": record["receipt"]}
            if record and record["state"] == "claimed":
                if owner_is_alive(record) is True:
                    raise PlanPaused(f"Send claim still owned for {key}")
                raise UnknownOutcome(f"Unknown writer outcome for {key}: claim exists without a saved receipt")
            if record and record["state"] == "unknown":
                raise UnknownOutcome(f"Unknown writer outcome for {key}: {record['reason']}")
            if record and record["state"] != "not-sent":
                raise Stop(f"Unexpected send state for {key}")
            claim = {
                **current_owner_fields(), "state": "claimed", "base": (record or {}).get("base", data["base"]),
                "at": self.clock(), "decisions": (record or {}).get("decisions", []),
            }
            if self.store.compare_and_swap(key, record, claim):
                break
        try:
            receipt = self.writer.submit(data["brief"], Base(**claim["base"]))
            if not receipt:
                raise Stop("No receipt returned")
        except NotSent as error:
            # Nothing was launched: release the claim so the run can resume.
            self.store.compare_and_swap(key, claim, {**claim, "state": "not-sent"})
            raise error.cause from None
        except Exception as error:
            reason = str(error) if isinstance(error, (Stop, Transient)) else f"submit raised {type(error).__name__}"
            self.store.compare_and_swap(key, claim, {**claim, "state": "unknown", "reason": reason})
            raise UnknownOutcome(f"Unknown writer outcome for {key}: {reason}") from None
        if not self.store.compare_and_swap(key, claim, {**claim, "state": "sent", "receipt": receipt}):
            raise UnknownOutcome(f"Unknown writer outcome for {key}: receipt was not saved")
        return {**data, "base": claim["base"], "receipt": receipt}

    def poll(self, data):
        key = send_key(data)
        record = self.store.read(key)
        if record["state"] in {"claimed", "unknown", "not-sent"}:
            # Use the same claim and decision checks even when resuming at poll.
            self.send(data)
            record = self.store.read(key)
        base = Base(**record["base"])
        if record["state"] != "result":
            receipt = record["receipt"]
            try:
                artifact = self.writer.poll(receipt, base)
                if artifact is not None:
                    if artifact.branch != base.branch:
                        raise Stop("Writer returned a different destination branch")
                    outcome = {"head": sha(artifact.head)}
            except ConfigurationError:
                raise
            except Stop as error:
                outcome = {"failure": str(error)}
            else:
                if artifact is None:
                    if self.clock() < record["at"] + self.writer_deadline:
                        raise PlanPaused(f"{self.writer_label} {receipt} is pending")
                    reason = f"writer deadline exceeded ({receipt})"
                    if not self.store.compare_and_swap(key, record, {**record, "state": "unknown", "reason": reason}):
                        raise UnknownOutcome(f"Send record changed while recording the writer deadline for {key}")
                    raise UnknownOutcome(f"Unknown writer outcome for {key}: {reason}")
            record = {**record, **outcome, "state": "result"}
            self.store.write(key, record)
        if "failure" in record:
            raise Stop(f"{self.writer_label} {record['receipt']}: {record['failure']}")
        return {**data, "head": record["head"]}

    def plan(self, name, *steps):
        return Agent(name=name, engine=Plan(
            *steps, store=self.store, resume=True, checkpoint_key=f"{name}:v2",
        ))

    def ci(self, head):
        now = self.clock()
        key = f"ci:{head}"
        view_key = f"ci-view:{head}"
        self.store.compare_and_swap(key, None, now + CI_WINDOW)
        deadline = self.store.read(key)
        view = self.store.read(view_key)

        def wait(reason, wake):
            raise PlanPaused(f"{reason} on {head}; wake_at={wake:.3f}")

        if view and not view["stable"] and now < view["at"] + CI_STABILITY:
            wait("Waiting for stable CI", view["at"] + CI_STABILITY)
        try:
            checks = self.github.ci(head)
        except (ConfigurationError, Transient, RateLimited):
            self.store.delete(view_key)
            raise
        now = self.clock()
        states = {check["state"] for check in checks}
        if states & {"PENDING", "EXPECTED"} or not states - {"SKIPPED"}:
            self.store.delete(view_key)
            if now >= deadline:
                raise Stop("CI did not finish on the pinned head within three hours")
            wait("Waiting for CI", min(deadline, now + CI_STABILITY))
        failure = ci_failures(checks)
        if failure:
            self.store.delete(view_key)
        else:
            # Compare unmodified names without retaining potentially private text in state.
            digest = sha256(json.dumps(sorted(check["name"] for check in checks)).encode()).hexdigest()
            if not view or view["names"] != digest:
                self.store.write(view_key, {"names": digest, "at": now, "stable": False})
                wait("Waiting for stable CI", now + CI_STABILITY)
            if not view["stable"]:
                self.store.write(view_key, {**view, "stable": True})
        self.store.delete(key)
        return failure

    def step(self, fn, *, routes=()):
        name = fn.__name__

        async def execute(raw: str):
            quota_key = f"quota:{name}"
            retry_key = f"retry:{name}"
            quota = self.store.read(quota_key)
            retry = self.store.read(retry_key)
            data = json.loads(raw)
            now = self.clock()

            def cap_at_ci_deadline(now, wake):
                if name in {"check", "handoff"}:
                    deadline = self.store.read(f"ci:{data['item']['headRefOid']}")
                    if deadline is not None and now < deadline:
                        return min(deadline, wake)
                return wake

            def clear_waits():
                for key, record in ((quota_key, quota), (retry_key, retry)):
                    if record:
                        self.store.delete(key)

            try:
                if quota and now < quota["wake"]:
                    raise PlanPaused(f"Quota in {name}; wake_at={quota['wake']:.3f}")
                if retry and now < retry["wake"]:
                    raise PlanPaused(f"Transient {name}: {retry['reason']}; wake_at={retry['wake']:.3f}")
                try:
                    result = fn(data)
                    if inspect.isawaitable(result):
                        result = await result
                except (PlanPaused, ConfigurationError, UnknownOutcome):
                    clear_waits()
                    raise
                clear_waits()
                return result
            except RateLimited as limit:
                now = self.clock()
                deadline = quota["deadline"] if quota else now + QUOTA_WINDOW
                if now >= deadline:
                    reason = f"Blocked by quota in {name} after six hours"
                    self.store.write("terminal", reason)
                    raise Stop(reason) from None
                delay = 60 if limit.delay is None else max(1, limit.delay)
                wake = cap_at_ci_deadline(now, min(deadline, now + delay))
                self.store.write(quota_key, {"wake": wake, "deadline": deadline})
                raise PlanPaused(f"Quota in {name}; wake_at={wake:.3f}") from None
            except Transient as error:
                attempts = retry["attempts"] if retry else 0
                if attempts < len(RETRY_DELAYS):
                    now = self.clock()
                    wake = cap_at_ci_deadline(now, now + RETRY_DELAYS[attempts])
                    self.store.write(retry_key, {"attempts": attempts + 1, "wake": wake, "reason": str(error)})
                    raise PlanPaused(f"Transient {name}: {error}; wake_at={wake:.3f}") from None
                reason = f"{name} stopped after {attempts + 1} attempts: {error}"
                self.store.delete(retry_key)
                raise Transient(reason) from None
            except (ConfigurationError, UnknownOutcome):
                raise
            except Stop as error:
                self.store.write("terminal", str(error))
                raise

        routing = {route: when.field("route").equals(route) for route in routes}
        return Step(execute, name=name, routes=routing or None)


def operation(run, round_number, source, parent, branch, expected):
    marker = sha256(f"{run}:{round_number}".encode()).hexdigest()[:32]
    return asdict(Base(source, sha(parent), branch, expected, marker))


def produce_plan(flow, run, title, brief):
    github = flow.github
    branch = f"codex/pipeline-v1-{run}"

    def prepare(_):
        target = github.default_branch()
        if github.remote_head(branch) is not None:
            raise Stop(f"Run ID {run} already has a remote branch")
        return {"base": operation(run, 0, target, github.remote_head(target), branch, None),
                "target": target, "brief": brief, "run": run, "round": 0}

    def draft(data):
        head = data["head"]
        if github.remote_head(branch) != head:
            raise Stop("Published branch changed before opening the draft")
        pr = github.open_draft(branch, head, data["target"], title)
        outcome = {"status": "produced", "pr": pr["number"], "head": head, "url": pr["url"]}
        flow.store.write("outcome", outcome)
        return outcome

    return flow.plan("produce", *map(flow.step, (prepare, flow.send, flow.poll, draft)))


def land_plan(flow, number, reviewer, *, writer_engine="codex"):
    github = flow.github
    provider = reviewer.provider
    reviewer_name = f"{provider} (local)"

    def snapshot(data):
        pr = github.pr(number)
        if pr["state"] != "OPEN":
            raise Stop(f"PR #{number} is {pr['state']}; expected an open PR")
        if not pr["headRefName"].startswith("codex/pipeline-v1-"):
            raise Stop(f"PR #{number} does not use a pipeline branch")
        if "head" in data and pr["headRefOid"] != data["head"]:
            if pr["headRefOid"] == data["base"]["parent"]:
                raise Transient("GitHub still reports the correction's parent as the PR head")
            raise Stop("PR head changed after the correction was published")
        return {"item": pr, "round": data.get("round", 0),
                "run": pr["headRefName"].removeprefix("codex/pipeline-v1-")}

    def check(data):
        pr = github.pinned_pr(number, data["item"])
        if failed := flow.ci(pr["headRefOid"]):
            return {**data, "cause": "ci", "ci_failure": failed, "route": "revise"}
        return {**data, "route": "review"}

    async def review(data):
        pr = github.pinned_pr(number, data["item"])
        verdict, items, reset = await reviewer.review(
            pr, lambda: saved_findings(github.comments(number), github.login()))
        return {**data, "verdict": verdict, "findings": items, "reset": reset}

    def record(data):
        pr = github.pinned_pr(number, data["item"])
        verdict, head = data["verdict"], pr["headRefOid"]
        author = (pr.get("author") or {}).get("login")
        if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\[bot\])?", author or ""):
            raise Stop("Could not verify the real PR author")
        body = f"{REVIEW_MARKER}\nauthor: {author}\nreviewer: {reviewer_name}\nhead: {head}\nverdict: {verdict}\n\n"
        if provider == writer_engine:
            body += "Same provider, separate local reviewer session.\n\n"
        if data["reset"]:
            body += "Review session replaced using previous findings from this PR.\n\n"
        comment = github.post(number, review_comment(body, data["findings"]))
        return {**data, "comment": comment, "route": "handoff" if verdict == "no-blocking" else "revise"}

    def revise(data):
        if data["round"] >= MAX_FIXES:
            raise Stop(f"Correction budget exhausted on PR #{number}: "
                       f"{'red CI' if data.get('cause') == 'ci' else 'blocking verdict'}.")
        item = github.pinned_pr(number, data["item"])
        head, branch = item["headRefOid"], item["headRefName"]
        round_number = data["round"] + 1
        base = operation(data["run"], round_number, branch, head, branch, head)
        detail = (json.dumps(data["ci_failure"], ensure_ascii=False, indent=2)
                  if data.get("cause") == "ci" else findings_text(data["findings"]))
        brief = (f"Revise {github.name} PR #{number} with a focused change. Preserve its purpose. "
                 f"Use the evidence below to verify the issue before editing.\n\n{detail}")
        return {"base": base, "run": data["run"], "round": round_number, "brief": brief}

    def revision_sent(data):
        return flow.send(data)

    def revision_published(data):
        return {**flow.poll(data), "route": "snapshot"}

    def handoff(data):
        head = data["item"]["headRefOid"]
        pr = github.pr(number)
        if pr["state"] == "MERGED":
            if flow.store.read("ready_head") != head or pr["headRefOid"] != head:
                raise Stop("GitHub reports a merge without this pipeline's recorded ready head")
            outcome = {"status": "merged", "pr": number, "head": head, "url": pr["url"]}
            flow.store.write("outcome", outcome)
            return outcome
        require_mergeable(github.pinned_pr(number, data["item"]))
        if failed := flow.ci(head):
            return {**data, "cause": "ci", "ci_failure": failed, "route": "revise"}
        if data["verdict"] != "no-blocking" or not github.gate_accepts(number, head, data["comment"]):
            raise Stop("The owner merge gate refused the current-head verdict")
        require_mergeable(github.pinned_pr(number, data["item"]))
        flow.store.write("ready_head", head)
        raise PlanPaused(f"Ready for lead merge; head={head}")

    return flow.plan("land",
        flow.step(snapshot), flow.step(check, routes=("review", "revise")), flow.step(review),
        flow.step(record, routes=("revise", "handoff")), flow.step(revise), flow.step(revision_sent),
        flow.step(revision_published, routes=("snapshot",)), flow.step(handoff, routes=("revise",)),
    )
