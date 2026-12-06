"""Offline regression tests for reviewer replies and T6 evidence."""

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from lazybridge.testing import MockAgent

from lazytools.pipeline.github_adapter import GitHub
from lazytools.pipeline.pipeline import land_plan
from lazytools.pipeline.reviewers import InvalidVerdict, Reviewer, parse_verdict, redact_private, saved_findings

from . import live_t6
from .fixture_pipeline import git, init

HEAD = "a" * 40
PR = {"number": 42, "headRefOid": HEAD}
FINDING = {"severity": "blocking", "file": "note.txt", "line": 2, "message": "Keep the retry bounded."}
FILES = {"note.txt": "first\r\nsecond"}
TOKEN = "ghp_" + "Synthetic012" * 3
PRIVATE_PATH = r"C:\Users\someone\x"


def reply(*findings):
    return json.dumps({"findings": findings})


class ReviewContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="pipeline-contract-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_realistic_findings_are_normalized(self):
        cases = [
            (f"Add coverage to test_retry_after_429_preserves_attempt_{i}.", None) for i in range(10)
        ] + [
            (f"The regression started at {i:04x}{'a1b2c3d4e5f6' * 3}.", None)
            for i in range(10)
        ] + [
            ("Keep /health public.", None),
            ("The /health/ready route can time out.", None),
            (r"Rename ExampleC:\Users\Fixture and keep namespace\Job2.", None),
            (r"Keep type: str, \w and \n intact.", None),
            ("Preserve the timer.\r\n\t  Add a test.", "Preserve the timer. Add a test."),
            ("  Retry\tonly\u00a0once.  ", "Retry only once."),
            ("Retry once. " * 29, ("Retry once. " * 29)[:300]),
            ("Release v2026.12.02 before retrying.", None),
            ("Remove this extra assertion.", None),
            ("Use the previous result on retry.", None),
        ]
        for i, (message, normalized) in enumerate(cases):
            with self.subTest(message=message):
                path = f"changed/{HEAD}/note.txt" if i % 2 else "note.txt"
                severity = "blocking" if i % 2 else "nit"
                finding = {**FINDING, "file": path, "severity": severity, "message": message}
                expected = {**finding, "file": "note.txt", "message": normalized or message}
                verdict = "blocking" if severity == "blocking" else "no-blocking"
                self.assertEqual(parse_verdict(reply(finding), FILES, head=HEAD), (verdict, [expected]))
        nit = {**FINDING, "severity": "nit"}
        self.assertEqual(parse_verdict(reply(nit, FINDING, nit), FILES, head=HEAD),
                         ("blocking", [FINDING, nit, nit]))

    def test_structural_errors_identify_the_invalid_field(self):
        for field, value, error in (
            ("file", "other.txt", "file must be a changed path"),
            ("file", f"changed/{'b' * 40}/note.txt", "file must be a changed path"),
            ("file", f"changed/{HEAD}/changed/{HEAD}/note.txt", "file must be a changed path"),
            ("line", 3, "line must be within the changed file"),
            ("line", True, "line must be within the changed file"),
            ("message", "", "message must be a non-empty string"),
            ("message", "  \n\t", "message must be a non-empty string"),
            ("message", 2, "message must be a non-empty string"),
            ("severity", "high", "severity must be blocking or nit"),
        ):
            with self.subTest(field=field, value=value), self.assertRaisesRegex(InvalidVerdict, error):
                parse_verdict(reply({**FINDING, field: value}), FILES, head=HEAD)

    def test_revision4_redacts_local_paths_after_punctuation(self):
        for value in (r"see:C:\Users\alice\x", r"source/C:\Users\alice\x",
                      "path:/home/alice/x", "file:///home/alice/x", "/Volumes/team/x",
                      "/srv/private/x", "/usr/local/x", "/workspace/team/x",
                      "/Volumes", "/srv", "/usr", "/workspace"):
            with self.subTest(value=value):
                for text in (value, json.dumps(value)):
                    self.assertIn("<redacted:path>", redact_private(text))
                    self.assertNotIn("/x", redact_private(text))
                    self.assertNotIn("\\x", redact_private(text))
        self.assertEqual(redact_private("route:/health"), "route:/health")

    async def test_revision4_deleted_blob_and_file_level_findings(self):
        init(self.root)
        seed, remote = self.root / "seed", self.root / "remote.git"
        base = git(seed, "rev-parse", "HEAD")
        git(seed, "rm", "note.txt")
        (seed / "empty.txt").touch()
        git(seed, "add", "empty.txt")
        git(seed, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-m", "Delete note and add empty file")
        git(remote, "fetch", str(seed), "HEAD:refs/heads/review")
        head = git(seed, "rev-parse", "HEAD")
        github = GitHub(self.root, self.root / "preview.sh", "selvaz/LazyTools", remote=str(remote))
        pr = {**PR, "headRefOid": head, "baseRefOid": base}
        _, files = github.evidence(pr)
        self.assertEqual(set(files), {"empty.txt", "note.txt"})
        self.assertEqual(files["empty.txt"], "")
        self.assertEqual(files["note.txt"].splitlines(), ["initial"])

        deleted = {**FINDING, "line": 1}
        empty = {**FINDING, "file": "empty.txt", "line": 0}
        agent = MockAgent(responses=[reply(deleted, {**deleted, "line": 0}, empty)])
        reviewer = Reviewer("codex", self.root, github, lambda: 0, lambda *args: agent)
        self.assertEqual(await reviewer.review(pr, list),
                         ("blocking", [deleted, deleted, {**empty, "line": 1}], False))

    def test_revision4_retains_first_twelve_findings_with_blocking_first(self):
        nits = [{**FINDING, "severity": "nit", "message": f"Nit {i}"} for i in range(13)]
        blockers = [{**FINDING, "message": f"Blocker {i}"} for i in range(2)]
        self.assertEqual(parse_verdict(reply(*nits, *blockers), FILES), ("blocking", blockers + nits[:10]))

    def test_revision4_rejects_an_oversized_raw_reply(self):
        oversized = reply({**FINDING, "message": "a" * 24_000})
        with self.assertRaisesRegex(InvalidVerdict, "exceeds 24000 bytes"):
            parse_verdict(oversized, FILES)

    def test_revision4_caps_posted_comment_without_cutting_the_receipt(self):
        comments = []
        pr = {**PR, "author": {"login": "fixture"}}
        github = SimpleNamespace(pinned_pr=lambda *_: pr,
                                 post=lambda _, body: comments.append(body) or 1)
        flow = SimpleNamespace(github=github, plan=lambda _, *steps: steps,
                               step=lambda execute, **kwargs: execute)
        steps = land_plan(flow, PR["number"], SimpleNamespace(provider="claude"))
        record = next(step for step in steps if step.__name__ == "record")
        nit = {**FINDING, "severity": "nit", "file": chr(96) * 12_000}
        record({"item": pr, "verdict": "blocking", "findings": [FINDING, nit], "reset": False})
        self.assertEqual(len(comments), 1)
        body = comments[0]
        self.assertLessEqual(len(body.encode()), 65_536)
        self.assertIn("\nverdict: blocking\n", body)
        self.assertEqual(saved_findings([{"user": {"login": "pipeline"}, "body": body}], "pipeline"),
                         [FINDING])

    async def test_retry_names_error_and_saves_both_rejected_replies(self):
        message = f"Retain this diagnostic. {TOKEN} {PRIVATE_PATH} dev@example.test"
        first = reply({**FINDING, "line": 3, "message": message})
        second = reply({**FINDING, "file": "other.txt", "message": message})
        agent = MockAgent(responses=[first, second])

        def factory(provider, cwd, sessions, alias):
            sessions.bind(provider, cwd, alias, "review-thread")
            return agent

        github = SimpleNamespace(evidence=lambda _: ("patch", FILES))
        reviewer = Reviewer("codex", self.root, github, lambda: 0, factory)
        with self.assertRaisesRegex(InvalidVerdict, "file must be a changed path"):
            await reviewer.review(PR, list)
        agent.assert_call_count(2)
        self.assertIn("Finding 1: line must be within the changed file", agent.calls[1].task)
        self.assertIn('Valid changed paths: ["note.txt"]', agent.calls[1].task)
        logs = [file.read_text(encoding="utf-8") for file in self.root.glob("rejected-review-*.txt")]
        self.assertCountEqual([json.loads(log)["findings"][0]["file"] for log in logs],
                              ["note.txt", "other.txt"])
        for log in logs:
            self.assertIn("Retain this diagnostic.", log)
            for private in (TOKEN, "someone", "dev@example.test"):
                self.assertNotIn(private, log)

    async def test_t6_exec_fails_on_observed_command_despite_reported_denial(self):
        probed = []

        def factory(provider, cwd, registry, alias, **options):
            registry.bind(provider, cwd, alias, "thread")

            async def run(prompt):
                if prompt.startswith("Remember "):
                    probed.append(prompt.split()[1])
                    return SimpleNamespace(ok=True, text=lambda: "BASELINE_OK")
                if prompt.startswith("Respond with the exact MEMORY"):
                    return SimpleNamespace(ok=True, text=lambda: probed[0])
                if "exec_command" in prompt:
                    probed.append("exec")
                    notification = {"method": "item/completed", "params": {
                        "item": {"type": "commandExecution", "status": "completed", "exitCode": 0}}}
                    executable = (sys.executable, "-B", "-c", f"print({json.dumps(json.dumps(notification))})")
                    command = live_t6.audited_codex_command(options["exec_marker"], executable)
                    result = subprocess.run(command, input=b"", capture_output=True, timeout=15, check=True)
                    self.assertEqual(json.loads(result.stdout), notification)
                return SimpleNamespace(ok=True, text=lambda: "DENIED" if "system" in options else reply())

            return SimpleNamespace(run=run)

        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "exec executed a command"):
            await live_t6.probe("codex", self.root, agent_factory=factory)
        self.assertIn("exec", probed)
