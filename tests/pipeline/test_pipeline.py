"""T3-T5. Kill real workers and inspect provider and Git records independently."""

import json
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lazybridge import Store

from lazytools.pipeline.github_adapter import ci_path
from lazytools.pipeline.pipeline import ci_failures
from lazytools.pipeline.run import NEEDS_DECISION

from .fixture_pipeline import (
    BASE_TIME,
    BRANCH,
    CI_SUMMARY,
    FINDING,
    PLANTED_PATH,
    PLANTED_TOKEN,
    Services,
    git,
    init,
    workdir,
)

WORKER = Path(__file__).with_name("fixture_pipeline.py")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="pipeline-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        init(self.root)
        self.services = Services(self.root, "", "", BASE_TIME)

    def trace(self, name):
        path = self.root / name
        return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []

    def argv(self, mode, scenario, fault, now):
        return [sys.executable, "-B", str(WORKER), str(self.root), mode, scenario, fault, str(now)]

    def run_worker(self, mode, code, scenario="ok", now=BASE_TIME, *, auto_stable=True):
        for _ in range(5):
            result = subprocess.run(self.argv(mode, scenario, "", now), capture_output=True, timeout=60, text=True)
            output = result.stdout.splitlines()
            self.assertTrue(output, result.stderr)
            event = json.loads(output[-1])
            if auto_stable and result.returncode == 2 and "Waiting for stable CI" in event["reason"]:
                now = int(event["wake_at"])
                continue
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return event
        self.fail("Worker kept pausing after the CI stability interval")

    def claim(self, mode="produce", round_number=0):
        with Store(db=str(workdir(self.root, mode) / "state.sqlite")) as store:
            return store.read(f"send:fixture:{round_number}")

    def kill(self, mode, point, *, while_paused=None):
        now = BASE_TIME
        if mode == "land":
            initial = self.run_worker("land", 2, auto_stable=False)
            now = int(initial["wake_at"])
        signal = self.root / "reached"
        signal.unlink(missing_ok=True)
        with subprocess.Popen(self.argv(mode, "ok", point, now),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as child:
            try:
                deadline = time.monotonic() + 40
                while not signal.exists() and child.poll() is None and time.monotonic() < deadline:
                    time.sleep(.025)
                if not signal.exists():
                    child.kill()
                    self.fail(f"Worker did not reach {point}: {child.communicate()}")
                self.assertEqual(signal.read_text(), point)
                if while_paused:
                    while_paused()
            finally:
                child.kill()
                child.communicate(timeout=10)
            self.assertNotEqual(child.returncode, 0)

    def assert_produced_once(self, head=None):
        result = self.run_worker("produce", 0)
        self.assertEqual(result["status"], "produced")
        self.assertEqual(result["pr"], 17)
        self.assertEqual(len(self.trace("sends")), 1)
        self.assertEqual(len(self.trace("pr-effects")), 1)
        self.assertEqual(result["head"], self.services.head(BRANCH))
        if head:
            self.assertEqual(result["head"], head)
        return result

    def test_t3_claim_crash_and_concurrent_runner(self):
        self.kill("produce", "claimed", while_paused=lambda: self.run_worker("produce", 5))
        self.assertIn("without a saved receipt", self.run_worker("produce", NEEDS_DECISION)["reason"])
        self.assertEqual(self.trace("sends"), [])
        self.assertEqual(self.trace("pr-effects"), [])

    def test_t3_accepted_send_with_rewritten_title(self):
        self.kill("produce", "cloud")
        self.assertEqual([task["title"] for task in self.trace("sends")], ["Rewritten title 1"])
        output = subprocess.run(self.argv("produce", "ok", "", BASE_TIME), capture_output=True, text=True, timeout=60)
        self.assertEqual(len(self.trace("sends")), 1, output.stdout)
        self.assertEqual(output.returncode, NEEDS_DECISION, output.stdout)
        self.assertIn("without a saved receipt", output.stdout)
        self.assertEqual(self.trace("pr-effects"), [])
        decision = self.run_worker("decide-sent", 0)
        self.assertEqual(decision["receipt"], self.trace("sends")[0]["id"])
        self.assertEqual(self.claim()["decisions"][0]["choice"], "sent")
        self.assert_produced_once()
        self.assertEqual({row["id"] for row in self.trace("reads")}, {"task_fake_1"})

    def test_t3_decide_not_sent_after_claim_only_crash(self):
        self.kill("produce", "claimed")
        self.assertEqual(self.trace("sends"), [])
        self.assertEqual(self.run_worker("produce", NEEDS_DECISION)["status"], "needs-decision")
        self.assertEqual(self.run_worker("decide-not-sent", 0)["choice"], "not-sent")
        self.assert_produced_once()
        self.assertEqual(self.claim()["decisions"][0]["choice"], "not-sent")

    def test_t3_cas_contention_without_plan_lock_and_parent_drift(self):
        work = workdir(self.root, "produce")
        work.mkdir(parents=True)
        with Store(db=str(work / "state.sqlite")):
            pass
        argv = self.argv("claim-only", "ok", "race-cas", BASE_TIME)
        with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as first, \
             subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as second:
            for worker in (first, second):
                out, err = worker.communicate(timeout=50)
                self.assertIn(worker.returncode, {0, 2}, out + err)
        self.assertEqual(len(list(self.root.glob("cas-*"))), 2)
        self.assertEqual(len(self.trace("sends")), 1)
        original = self.claim()
        self.assertEqual(original["state"], "sent")
        self.services.force_new_head("main")
        self.assertEqual(self.run_worker("claim-only", 0)["receipt"], original["receipt"])
        self.assertEqual(self.claim()["base"], original["base"])
        self.assertEqual(len(self.trace("sends")), 1)

    def test_t3_saved_receipt(self):
        self.kill("produce", "sent")
        self.assert_produced_once()
        self.assertEqual({row["id"] for row in self.trace("reads")}, {"task_fake_1"})

    def test_t3_pushed_branch(self):
        self.kill("produce", "push")
        head = self.services.head(BRANCH)
        reads = self.trace("reads")
        self.assert_produced_once(head)
        self.assertEqual(self.trace("reads"), reads)

    def test_t3_draft_created(self):
        self.kill("produce", "pr")
        self.assert_produced_once()
        self.assert_produced_once()

    def test_t3_review_interrupted(self):
        produced = self.assert_produced_once()
        self.kill("land", "review")
        self.assertEqual(self.services.read("comments", []), [])
        ready = self.run_worker("land", 6)
        self.assertEqual(ready["head"], produced["head"])
        self.assertEqual(len(self.trace("review-turns")), 2)
        self.assertEqual(len(self.trace("sends")), 1)
        self.assertEqual(len(self.trace("pr-effects")), 1)
        self.assertEqual(len(self.services.read("comments")), 1)
        self.assertNotIn("MERGED", self.services.read("pr-state", "OPEN"))
        self.services.write("pr-state", "MERGED")
        self.assertEqual(self.run_worker("land", 0)["status"], "merged")

    def test_t3_comment_created(self):
        self.assert_produced_once()
        self.kill("land", "comment")
        self.run_worker("land", 6)
        self.assertEqual(len(self.services.read("comments")), 1)
        self.assertEqual(len(self.trace("review-turns")), 1)

    def test_t4_writer_error(self):
        self.assertIn("ended in ERROR", self.run_worker("produce", 3, "failed")["reason"])

    def test_expired_cloud_login_resumes_the_saved_receipt_after_login(self):
        blocked = self.run_worker("produce", 3, "codex-login-expired")
        self.assertIn("codex login", blocked["reason"])
        self.assertEqual(self.claim()["state"], "sent")
        self.assertEqual(self.claim()["receipt"], "task_fake_1")
        with Store(db=str(workdir(self.root, "produce") / "state.sqlite")) as store:
            self.assertIsNone(store.read("terminal"))
            self.assertIsNone(store.read("retry:poll"))
        self.assert_produced_once()
        self.assertEqual({row["id"] for row in self.trace("reads")}, {"task_fake_1"})

    def test_t4_empty_patch(self):
        self.assertIn("empty patch", self.run_worker("produce", 3, "empty")["reason"])

    def test_t4_unappliable_patch(self):
        self.assertIn("could not be applied", self.run_worker("produce", 3, "unappliable")["reason"])

    def test_t4_pending_exit_one(self):
        self.assertIn("pending", self.run_worker("produce", 2, "pending")["reason"])
        self.assert_produced_once()

    def test_t4_submit_429_is_unknown(self):
        self.assertIn("Unknown writer outcome", self.run_worker("produce", NEEDS_DECISION, "send429")["reason"])
        self.run_worker("produce", NEEDS_DECISION)
        self.assertEqual(len(self.trace("sends")), 1)
        self.assertEqual(self.claim()["state"], "unknown")
        self.assertIsInstance(self.claim()["owner_pid"], int)
        self.assertIn("exit 1", self.claim()["reason"])
        self.assertIn("throttled", self.claim()["reason"])
        self.assertEqual(self.trace("reads"), [])

    def test_t4_retry_after(self):
        result = self.run_worker("produce", 2, "rate")
        self.assertEqual(result["wake_at"], BASE_TIME + 240)
        self.run_worker("produce", 2, "rate", now=BASE_TIME + 239)
        self.assertEqual(len(self.trace("reads")), 1)
        self.run_worker("produce", 0, now=BASE_TIME + 240)
        self.assertEqual(len(self.trace("sends")), 1)

    def test_t4_quota_budget(self):
        paused = self.run_worker("produce", 2, "quota")
        limit = BASE_TIME + 21600
        self.assertEqual(paused["wake_at"], limit)
        self.run_worker("produce", 2, "quota", now=limit - 1)
        self.assertIn("after six hours", self.run_worker("produce", 3, "quota", now=limit)["reason"])
        self.assertEqual(len(self.trace("reads")), 2)

    def test_t4_quota_resumes_at_reset(self):
        self.assertEqual(self.run_worker("produce", 2, "reset")["wake_at"], BASE_TIME + 3600)
        self.run_worker("produce", 0, "reset", now=BASE_TIME + 3600)
        self.assertEqual(len(self.trace("sends")), 1)

    def test_t4_transient_errors_bound_and_preserve_evidence(self):
        for scenario, evidence, trace in (
            ("unknown-status", "MYSTERY", "reads"),
            ("gh-error", "GitHub api", "gh-failures"),
            ("git-error", "Git ls-remote", "git-failures"),
        ):
            with self.subTest(scenario=scenario):
                if scenario != "unknown-status":
                    self.setUp()
                now = BASE_TIME
                for delay in (15, 30, 60):
                    waiting = self.run_worker("produce", 2, scenario, now)
                    self.assertIn(evidence, waiting["reason"])
                    self.assertEqual(waiting["wake_at"], now + delay)
                    now += delay
                blocked = self.run_worker("produce", 3, scenario, now)
                self.assertIn("after 4 attempts", blocked["reason"])
                self.assertIn(evidence, blocked["reason"])
                self.assertEqual(len(self.trace(trace)), 4)
                self.assertEqual(len(self.trace("sends")), int(scenario == "unknown-status"))
                step = "poll" if scenario == "unknown-status" else "prepare"
                with Store(db=str(workdir(self.root, "produce") / "state.sqlite")) as store:
                    self.assertIsNone(store.read("terminal"))
                    self.assertIsNone(store.read(f"retry:{step}"))
                waiting = self.run_worker("produce", 2, scenario, now + 60)
                self.assertEqual(waiting["wake_at"], now + 75)
                self.run_worker("produce", 0, now=now + 75)
                self.assertEqual(len(self.trace("sends")), 1)

    def test_t4_patch_cannot_touch_github_workflows(self):
        self.assertIn("CI or workflow", self.run_worker("produce", 3, "github-ci-file")["reason"])
        self.assertEqual(self.trace("pr-effects"), [])
        self.assertNotIn(BRANCH, self.services.shell(["git", "ls-remote", str(self.services.remote)]).stdout.decode())

    def test_t4_patch_cannot_touch_other_ci_config(self):
        self.assertIn("CI or workflow", self.run_worker("produce", 3, "other-ci-file")["reason"])
        self.assertEqual(self.trace("pr-effects"), [])

    def test_t4_docs_under_ci_are_allowed_and_writer_gets_scope(self):
        result = self.run_worker("produce", 0, "docs-ci-file")
        self.assertEqual(git(self.services.remote, "show", f"{result['head']}:docs/ci/x.md"), "fixture")
        self.assertIn("Do not touch CI or workflow files", self.trace("sends")[0]["prompt"])
        for path in (".github/a.yml", ".gitlab-ci.test.yml", "azure-pipelines.yml",
                     ".circleci/config.yml", "Jenkinsfile"):
            self.assertTrue(ci_path(path), path)
        self.assertFalse(ci_path("docs/ci/x.md"))

    def test_t4_ci_incomplete_states_and_different_oid(self):
        self.assert_produced_once()
        for scenario in ("ci-pending", "ci-skipped", "ci-missing"):
            with self.subTest(scenario=scenario):
                self.assertIn("Waiting for CI", self.run_worker("land", 2, scenario)["reason"])
        self.assertIn("did not match", self.run_worker("land", 3, "wrong-ci-oid")["reason"])
        self.assertFalse(self.trace("review-turns"))

    def test_t4_ci_three_hour_deadline(self):
        self.assert_produced_once()
        self.run_worker("land", 2, "ci-pending")
        end = BASE_TIME + 3 * 3600
        self.assertEqual(self.run_worker("land", 2, "ci-pending", end - 1)["wake_at"], end)
        self.assertIn("within three hours", self.run_worker("land", 3, "ci-pending", end)["reason"])
        self.assertEqual(len(self.trace("ci-reads")), 3)

    def test_green_ci_after_deadline_resumes_through_stability_and_gate(self):
        produced = self.assert_produced_once()
        self.run_worker("land", 2, "ci-pending")
        resumed_at = BASE_TIME + 3 * 3600 + 60
        paused = self.run_worker("land", 2, "ok", resumed_at, auto_stable=False)
        self.assertIn("Waiting for stable CI", paused["reason"])
        self.assertEqual(paused["wake_at"], resumed_at + 30)
        ready = self.run_worker("land", 6, "ok", int(paused["wake_at"]))
        self.assertEqual(ready["head"], produced["head"])
        self.assertEqual(len(self.trace("gate-reads")), 1)

    def test_ci_quota_after_outage_rechecks_at_deadline_and_resumes(self):
        self.assert_produced_once()
        self.run_worker("land", 2, "ci-pending-then-quota")
        ci_deadline = BASE_TIME + 3 * 3600
        paused = self.run_worker("land", 2, "ci-pending-then-quota", ci_deadline - 30)
        self.assertEqual(paused["wake_at"], ci_deadline)
        paused = self.run_worker("land", 2, "ci-quota", ci_deadline + 60)
        self.assertEqual(paused["wake_at"], ci_deadline + 300)
        quota_deadline = ci_deadline - 30 + 6 * 3600
        self.run_worker("land", 6, "ok", quota_deadline + 60)
        self.assertEqual(len(self.trace("gate-reads")), 1)

    def test_t4_ci_lone_success_waits_for_stabilization(self):
        self.assert_produced_once()
        paused = self.run_worker("land", 2, "ci-lone", auto_stable=False)
        self.assertIn("Waiting for stable CI", paused["reason"])
        self.assertEqual(paused["wake_at"], BASE_TIME + 30)
        self.run_worker("land", 2, "ci-lone", BASE_TIME + 29, auto_stable=False)
        self.assertEqual(len(self.trace("ci-reads")), 1)
        self.assertFalse(self.trace("review-turns"))
        self.assertFalse(self.trace("gate-reads"))
        self.run_worker("land", 6, "ci-lone", BASE_TIME + 30, auto_stable=False)

    def test_t4_ci_late_registered_check_restarts_stability(self):
        self.assert_produced_once()
        self.run_worker("land", 2, "ci-lone", auto_stable=False)
        pending = self.run_worker("land", 2, "ci-late-pending", BASE_TIME + 30, auto_stable=False)
        self.assertIn("Waiting for CI", pending["reason"])
        complete = self.run_worker("land", 2, "ci-late-complete", BASE_TIME + 60, auto_stable=False)
        self.assertEqual(complete["wake_at"], BASE_TIME + 90)
        self.assertFalse(self.trace("review-turns"))
        self.run_worker("land", 6, "ci-late-complete", BASE_TIME + 90, auto_stable=False)

    def test_t4_ci_two_complete_reads_with_different_names_do_not_pass(self):
        self.assert_produced_once()
        self.run_worker("land", 2, "ci-lone", auto_stable=False)
        renamed = self.run_worker("land", 2, "ci-renamed", BASE_TIME + 30, auto_stable=False)
        self.assertEqual(renamed["wake_at"], BASE_TIME + 60)
        self.assertFalse(self.trace("gate-reads"))
        self.run_worker("land", 6, "ci-renamed", BASE_TIME + 60, auto_stable=False)

    def test_t4_red_final_reread_precedes_gate_and_consumes_budget(self):
        self.assert_produced_once()
        result = self.run_worker("land", 3, "red-final")
        self.assertIn("red CI", result["reason"])
        self.assertEqual(len(self.trace("sends")), 3)
        self.assertEqual(len(self.trace("ci-reads")), 9)
        self.assertFalse(self.trace("gate-reads"))

    def test_stale_pr_head_after_correction_retries_without_resubmitting(self):
        produced = self.assert_produced_once()
        paused = self.run_worker("land", 2, "stale-correction")
        corrected = self.services.head(BRANCH)
        self.assertNotEqual(produced["head"], corrected)
        self.assertEqual(self.services.read("correction-head-seen"), corrected)
        self.assertIn("correction's parent", paused["reason"])
        ready = self.run_worker("land", 6, "stale-correction", int(paused["wake_at"]))
        self.assertEqual(ready["head"], corrected)
        self.assertEqual(len(self.trace("sends")), 2)

    def test_unexpected_pr_head_after_correction_stops(self):
        self.assert_produced_once()
        blocked = self.run_worker("land", 3, "unexpected-correction")
        self.assertIn("head changed after the correction", blocked["reason"])
        self.assertFalse(self.trace("review-turns"))

    def test_t4_red_ci_consumes_a_correction(self):
        self.assert_produced_once()
        result = self.run_worker("land", 6, "red-once")
        self.assertEqual(result["head"], self.services.head(BRANCH))
        self.assertEqual(len(self.trace("sends")), 2)
        self.assertEqual(len(self.trace("review-turns")), 1)
        detail = json.loads(self.trace("sends")[1]["prompt"].rsplit("\n\n", 1)[1])
        self.assertEqual(detail, {"failed_checks": [{"name": "integration only", "state": "FAILURE",
                                                     "summary": CI_SUMMARY}], "omitted": 0})

    def test_t4_neutral_requires_correction_and_ci_diagnostics_are_capped(self):
        initial = self.assert_produced_once()["head"]
        ready = self.run_worker("land", 6, "neutral")
        self.assertNotEqual(ready["head"], initial)
        detail = json.loads(self.trace("sends")[1]["prompt"].rsplit("\n\n", 1)[1])
        self.assertEqual(detail["failed_checks"][0]["state"], "NEUTRAL")
        checks = [{"name": "integration", "state": "FAILURE", "summary": "x" * 301 + "\nother"}] * 13
        bounded = ci_failures(checks)
        self.assertEqual(bounded["omitted"], 1)
        self.assertEqual(len(bounded["failed_checks"]), 12)
        self.assertEqual(bounded["failed_checks"][0]["summary"], "x" * 300)
        checks[0] = {**checks[0], "summary": "Private: example@domain.test"}
        self.assertEqual(ci_failures(checks)["failed_checks"][0]["summary"], "[redacted]")

    def test_t4_three_red_heads(self):
        self.assert_produced_once()
        self.assertIn("red CI", self.run_worker("land", 3, "red")["reason"])
        self.assertEqual(len(self.trace("sends")), 3)
        self.assertEqual(len(self.trace("review-turns")), 0)

    def test_t4_third_blocking_verdict(self):
        self.assert_produced_once()
        self.assertIn("budget exhausted", self.run_worker("land", 3, "blocking")["reason"])
        self.assertEqual(len(self.trace("sends")), 3)
        comments = self.services.read("comments")
        self.assertEqual(len(comments), 3)
        self.assertTrue(all("\nverdict: blocking\n" in c["body"] for c in comments))
        self.assertEqual(len({re.split("head: |\nverdict:", c["body"])[1] for c in comments}), 3)

    def test_blocking_correction_no_blocking_ready(self):
        initial = self.assert_produced_once()
        self.services.write("comments", [{"id": 2, "user": {"login": "stranger"},
                                          "body": "UNTRUSTED_DISCUSSION_SHOULD_STAY_OUT"}])
        ready = self.run_worker("land", 6, "block-once")
        self.assertNotEqual(ready["head"], initial["head"])
        self.assertEqual(ready["head"], self.services.head(BRANCH))
        first, corrected = self.trace("sends")
        self.assertEqual(corrected["parent"], initial["head"])
        self.assertEqual(json.loads(corrected["prompt"].rsplit("\n\n", 1)[1]), [FINDING])
        self.assertNotIn("UNTRUSTED_DISCUSSION_SHOULD_STAY_OUT", corrected["prompt"])
        self.assertEqual(self.claim("land", 1)["receipt"], corrected["id"])
        self.assertEqual(self.claim()["receipt"], first["id"])
        comments = self.services.read("comments")[1:]
        self.assertIn("\nauthor: fixture-author\n", comments[0]["body"])
        self.assertIn("\nverdict: blocking\n", comments[0]["body"])
        self.assertIn("\nverdict: no-blocking\n", comments[1]["body"])

    def test_t5_missing_review_json(self):
        self.assert_produced_once()
        self.assertIn("not valid JSON", self.run_worker("land", 3, "missing")["reason"])
        self.assertEqual(self.services.read("comments", []), [])
        self.assertEqual(len(self.trace("review-turns")), 2)

    def test_t5_unrecognized_finding_severity(self):
        self.assert_produced_once()
        self.assertIn("severity must be blocking or nit", self.run_worker("land", 3, "invalid")["reason"])
        self.assertEqual(self.services.read("comments", []), [])

    def test_t5_gate_rejection(self):
        self.assert_produced_once()
        self.assertIn("gate refused", self.run_worker("land", 3, "gate")["reason"])

    def test_t5_gate_cannot_clear_different_head(self):
        self.assert_produced_once()
        self.assertIn("gate refused", self.run_worker("land", 3, "wrong-gate-head")["reason"])

    def test_t5_gate_cannot_clear_different_comment_id(self):
        self.assert_produced_once()
        self.assertIn("gate refused", self.run_worker("land", 3, "wrong-gate-comment")["reason"])

    def test_t5_gate_pass_with_moving_base(self):
        produced = self.assert_produced_once()
        base = self.services.head("main")
        ready = self.run_worker("land", 6, "base-moves")
        self.assertEqual(ready["head"], produced["head"])
        self.assertNotEqual(self.services.head("main"), base)
        self.assertEqual(self.trace("gate-reads"), [{"head": produced["head"], "comment": 71}])

    def test_t5_wait_mergeability_then_stop_on_conflict(self):
        self.assert_produced_once()
        self.assertIn("Waiting for GitHub mergeability", self.run_worker("land", 2, "unknown-merge")["reason"])
        self.assertIn("merge conflict", self.run_worker("land", 3, "conflict")["reason"])
        self.assertFalse(self.trace("gate-reads"))

    def test_t5_unknown_file_finding_has_no_public_effect(self):
        self.assert_produced_once()
        self.assertIn("file must be a changed path", self.run_worker("land", 3, "unknown-file")["reason"])
        self.assertFalse(self.services.read("comments", []))
        self.assertEqual(len(self.trace("sends")), 1)

    def test_t5_nit_only_review_is_ready_without_correction(self):
        self.assert_produced_once()
        self.run_worker("land", 6, "nit")
        body = self.services.read("comments")[0]["body"]
        self.assertIn("\nverdict: no-blocking\n", body)
        self.assertIn('"severity": "nit"', body)
        self.assertEqual(len(self.trace("sends")), 1)

    def test_t5_receipt_posts_redacted_finding(self):
        self.assert_produced_once()
        self.run_worker("land", 6, "private-nit")
        body = self.services.read("comments")[0]["body"]
        self.assertIn("\nverdict: no-blocking\n", body)
        posted = json.loads(body.split("\n```json\n", 1)[1].removesuffix("\n```"))
        message = posted["findings"][0]["message"]
        self.assertIn("Remove ", message)
        self.assertIn("Contact ", message)
        for value in (PLANTED_TOKEN, PLANTED_PATH, "someone", "dev@example.test"):
            self.assertNotIn(value, message)
            self.assertNotIn(value, body)

    def test_t5_push_during_handoff(self):
        produced = self.assert_produced_once()
        self.assertIn("changed", self.run_worker("land", 3, "race")["reason"])
        self.assertNotEqual(self.services.head(BRANCH), produced["head"])


if __name__ == "__main__":
    unittest.main()
