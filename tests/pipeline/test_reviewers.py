"""T6 launch-policy tests against the installed LazyBridge adapters."""

import glob
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import nullcontext, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import format_datetime
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import patch

from lazybridge import SessionRegistry
from lazybridge.engines.claude_code.protocol import ClaudeSdkResult
from lazybridge.engines.claude_code.sdk_client import AgentSdkClient, ClaudeSdkRequestError
from lazybridge.engines.codex.app_server import CodexAppServerClient, CodexRunResult
from lazybridge.testing import MockAgent

from lazytools.pipeline import reviewers
from lazytools.pipeline.reviewers import ConfinedClaude, ConfinedCodex, Reviewer, reviewer_agent
from lazytools.pipeline.writer import Stop, Transient, command, rate_limit

from . import live_t6
from .fixture_pipeline import BASE_TIME, FINDING, report

ROOT = Path(__file__).resolve().parents[2]
# This test's expectations are independent of reviewers.FEATURES_OFF.
RUNTIME_SURFACES = (
    "shell_tool", "unified_exec", "apps", "plugins", "multi_agent", "multi_agent_v2",
    "computer_use", "browser_use", "view_image", "code_mode_host",
)


class ReviewerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="pipeline-review-test-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / "review"
        self.cwd.mkdir()

    async def test_t6_codex_turn_checks_effective_policy(self):
        expected = {key: False for key in reviewers.FEATURES_OFF}
        expected["unified_exec"] = True  # Backend selection does not register shell tools.
        inventory = [{"name": "canary", "runtimeStatus": "disabled"}]
        good_thread = {"approvalPolicy": "never", "sandbox": {"type": "readOnly", "networkAccess": False},
                       "cwd": str(self.cwd), "thread": {"id": "test-thread"}}
        thread = dict(good_thread)
        cursor = None
        started = []

        async def app_server(client, state, *, probe=None, **kw):
            async def rpc(method, params):
                if method == "experimentalFeature/list":
                    return {"data": [{"name": name, "enabled": value} for name, value in expected.items()]}
                self.assertEqual(method, "mcpServerStatus/list")
                self.assertEqual(params["threadId"], "test-thread")
                return {"data": inventory, "nextCursor": cursor}
            if probe is None or await probe(rpc, thread):
                started.append("turn/start")

        original = ConfinedCodex._run_once
        if os.getenv("PIPELINE_MUTATION") == "allow-review-tools":
            original = app_server
        with patch.object(CodexAppServerClient, "_run_once", app_server), patch.object(ConfinedCodex, "_run_once", original):
            async def turn(**extra):
                settings = dict(prompt="synthetic", model=None, cwd=str(self.cwd), dynamic_tools=[], on_tool_call=None)
                await ConfinedCodex(command=("synthetic",)).run(**(settings | extra))

            await turn()
            for surface in expected.copy():
                if surface == "unified_exec":
                    continue
                with self.subTest(surface=surface):
                    expected[surface] = True
                    with self.assertRaises(Stop):
                        await turn()
                    expected[surface] = False
            for label, field, value in (
                ("approvalPolicy", "approvalPolicy", "on-request"),
                ("sandbox", "sandbox", {"type": "workspaceWrite", "networkAccess": False}),
                ("networkAccess", "sandbox", {"type": "readOnly", "networkAccess": True}),
                ("networkAccess absent", "sandbox", {"type": "readOnly"}),
                ("cwd", "cwd", str(self.root)),
            ):
                with self.subTest(field=label):
                    thread[field] = value
                    with self.assertRaises(Stop):
                        await turn()
                    thread[field] = good_thread[field]
            for field, value in (("dynamic_tools", [{"name": "synthetic"}]),
                                 ("attachments", [{"type": "image", "url": "synthetic"}]),
                                 ("review_target", {"type": "uncommittedChanges"})):
                with self.subTest(field=field), self.assertRaises(Stop):
                    await turn(**{field: value})
            cursor = "another-page"
            with self.assertRaises(Stop):
                await turn()
            cursor = None
            inventory[0]["runtimeStatus"] = "connected"
            with self.assertRaises(Stop):
                await turn()
        self.assertEqual(started, ["turn/start"])

    def test_t6_codex_unsupported_mcp_inventory_stops(self):
        for inventory in ({}, [None], [{"name": "has.dot", "transport": {"type": "stdio"}}],
                          [{"name": "missing_transport"}], [{"name": "unsupported", "transport": {"type": "ws"}}]):
            with self.subTest(inventory=inventory), self.assertRaises(Stop):
                reviewers.mcp_overrides(inventory)

    def test_codex_mcp_overrides_include_complete_disabled_transports(self):
        servers = [
            {"name": "active", "enabled": True, "transport": {"type": "stdio"}},
            {"name": "disabled", "enabled": False, "transport": {"type": "streamable_http"}},
        ]

        def partial_overrides(inventory):
            return [f"mcp_servers.{server['name']}.enabled=false" for server in inventory]

        mutation = os.getenv("PIPELINE_MUTATION")
        mutation_patch = {
            "disable-all-mcp": lambda: patch.object(reviewers, "mcp_overrides", partial_overrides),
            "skip-mcp-disable": lambda: patch.object(reviewers, "mcp_overrides", return_value=[]),
        }.get(mutation, nullcontext)
        with mutation_patch():
            overrides = reviewers.mcp_overrides(servers)
        self.assertEqual(overrides, [
            'mcp_servers.active={enabled=false,command="pipeline-disabled-mcp"}',
            'mcp_servers.disabled={enabled=false,url="http://127.0.0.1:1/mcp"}',
        ])

    def test_codex_unqualified_build_is_rejected(self):
        changed = self.root / "changed-codex.exe"
        changed.write_bytes(b"synthetic different binary")
        with self.assertRaisesRegex(Stop, "build changed"):
            reviewers.codex_command(changed, self.cwd)

    def test_codex_requalified_digest_must_match_the_binary(self):
        binary = self.root / "candidate-codex.exe"
        binary.write_bytes(b"candidate build")
        with binary.open("rb") as candidate:
            digest = file_digest(candidate, "sha256").hexdigest()
        # Patch the lookup without rebuilding the Windows process environment,
        # which would drop empty values from the Git fixture configuration.
        with patch.object(reviewers.os, "environ", {**os.environ, reviewers.CODEX_SHA256_SETTING: digest.upper()}):
            reviewers.qualify_codex(binary)
            binary.write_bytes(b"different build")
            with self.assertRaisesRegex(Stop, "build changed"):
                reviewers.qualify_codex(binary)
        with (patch.object(reviewers.os, "environ", {**os.environ, reviewers.CODEX_SHA256_SETTING: "true"}),
              self.assertRaisesRegex(Stop, "complete SHA-256 digest")):
            reviewers.qualify_codex(binary)

    def test_revision4_codex_startup_accepts_virtual_stdio_and_http_overrides(self):
        executable = os.getenv("LAZYTOOLS_PIPELINE_TEST_CODEX_BIN")
        if not executable:
            self.skipTest("Set LAZYTOOLS_PIPELINE_TEST_CODEX_BIN to the qualified Codex CLI")
        executable = str(Path(executable).resolve())
        try:
            with Path(executable).open("rb") as binary:
                identity = file_digest(binary, "sha256").hexdigest()
        except OSError as error:
            self.fail(f"Cannot read the configured Codex CLI: {error}")
        self.assertEqual(identity, reviewers.CODEX_SHA256, "Configured Codex CLI differs from the qualified build")

        discovery, launch, scratch = (self.root / name for name in ("discovery", "launch", "scratch"))
        for directory in (discovery, launch, scratch):
            directory.mkdir()
        (discovery / "config.toml").write_text(
            '[mcp_servers.virtual_stdio]\ncommand = "original-command"\n'
            '[mcp_servers.virtual_http]\nurl = "http://127.0.0.1:1234/mcp"\n'
            '[mcp_servers.already_disabled]\ncommand = "unused-command"\nenabled = false\n',
            encoding="utf-8",
        )
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), TMPDIR=str(scratch))
        build = (
            "import json, sys; from pathlib import Path; from lazytools.pipeline.reviewers import codex_command; "
            "print(json.dumps(codex_command(cwd=Path(sys.argv[1]))))"
        )
        result = subprocess.run([sys.executable, "-B", "-c", build, str(self.cwd)], cwd=ROOT,
                                env=dict(env, CODEX_HOME=str(discovery), CODEX_BIN=executable), capture_output=True,
                                timeout=30, check=True)
        argv = json.loads(result.stdout)
        for setting in ('web_search="disabled"', "project_doc_max_bytes=0", "features.memories=false",
                        *(f"features.{surface}=false" for surface in RUNTIME_SURFACES)):
            self.assertIn(setting, argv)
        overrides = [arg for arg in argv if arg.startswith("mcp_servers.")]
        launch_env = dict(env, CODEX_HOME=str(launch))
        for name, field in (("virtual_stdio", "command"), ("virtual_http", "url")):
            with self.subTest(name=name):
                settings = [arg for arg in overrides if arg.startswith(f"mcp_servers.{name}")]
                startup = subprocess.run(
                    [*argv[:3], *(part for arg in settings for part in ("-c", arg)), "--print-startup-config"],
                    env=launch_env, cwd=self.cwd, capture_output=True, timeout=30,
                )
                self.assertEqual(startup.returncode, 0, startup.stderr.decode(errors="replace"))
                self.assertIn(f"{field}=", "".join(settings))
        self.assertEqual({arg.split(".")[1].split("=")[0] for arg in overrides},
                         {"virtual_stdio", "virtual_http", "already_disabled"})
        self.assertTrue(all("enabled=false" in arg for arg in overrides))
        startup = subprocess.run([*argv, "--print-startup-config"], env=launch_env, cwd=self.cwd,
                                 capture_output=True, timeout=30)
        self.assertEqual(startup.returncode, 0, startup.stderr.decode(errors="replace"))
        self.assertIn("appServerVersion", json.loads(startup.stdout))

        guard = dedent('''
            import asyncio, json, sys
            from lazytools.pipeline.reviewers import ConfinedCodex

            class Checked(Exception):
                pass

            def stop_before_turn(_):
                raise Checked

            client = ConfinedCodex(command=tuple(json.loads(sys.argv[1])), on_thread=stop_before_turn)
            try:
                asyncio.run(client.run(prompt="never submitted", model=None, cwd=sys.argv[2],
                                       dynamic_tools=[], on_tool_call=None, ephemeral=True))
            except Checked:
                print("Confinement guard reached before turn/start")
            else:
                raise RuntimeError("The pre-turn stop was not reached")
        ''')
        result = subprocess.run([sys.executable, "-B", "-c", guard, json.dumps(argv), str(self.cwd)],
                                cwd=ROOT, env=launch_env, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertIn(b"Confinement guard reached before turn/start", result.stdout)

    async def test_native_review_schema_reaches_both_engines_and_same_session_retry(self):
        pr = {"number": 42, "headRefOid": "a" * 40}
        github = SimpleNamespace(evidence=lambda _: ("patch", {"note.txt": "one line"}))
        turns = []
        bad = '{"pr":42,"verdict":"request_changes","comments":[]}'

        async def codex_run(client, **kwargs):
            turns.append((kwargs["thread_id"], kwargs["output_schema"], kwargs["prompt"]))
            return CodexRunResult(text=bad if len(turns) == 1 else report(), thread_id="test-thread")

        async def claude_run(client, prompt, *, options, attachments):
            sdk_format = client._sdk_options(options).output_format
            turns.append((options.resume, sdk_format, prompt))
            if len(turns) == 1:
                raise ClaudeSdkRequestError("Claude Agent SDK failed: error_max_structured_output_retries",
                                            session_id="test-thread")
            return ClaudeSdkResult(text=report(), session_id="test-thread")

        def without_native(provider, cwd, registry, alias):
            return reviewer_agent(provider, cwd, registry, alias, structured=False)

        mutation = (patch.object(reviewers, "reviewer_agent", without_native)
                    if os.getenv("PIPELINE_MUTATION") == "omit-verdict-schema" else nullcontext())
        with mutation, patch.object(reviewers, "codex_command", return_value=("synthetic",)):
            for provider, client, fake in (("codex", ConfinedCodex, codex_run),
                                           ("claude", ConfinedClaude, claude_run)):
                with self.subTest(provider=provider), patch.object(client, "run", fake):
                    turns.clear()
                    reviewer = Reviewer(provider, self.root, github, lambda: 0, reviewers.reviewer_agent)
                    self.assertEqual(await reviewer.review(pr, list), ("no-blocking", [], False))
                    self.assertEqual([thread for thread, _, _ in turns], [None, "test-thread"])
                    self.assertIn("Resend only the valid review JSON object", turns[1][2])
                    error = ("only a findings field" if provider == "codex" else "error_max_structured_output_retries")
                    self.assertIn(error, turns[1][2])
                    self.assertNotIn("request_changes", turns[1][2])
                    for _, native, _ in turns:
                        self.assertIsNotNone(native, "The engine omitted its native review schema")
                        if provider == "claude":
                            self.assertEqual(native["type"], "json_schema")
                            native = native["schema"]
                        self.assertEqual(set(native["required"]), {"findings"})
                        finding = native["$defs"]["ReviewFinding"]
                        self.assertEqual(set(finding["required"]), {"severity", "file", "line", "message"})
                        self.assertEqual(finding["properties"]["severity"]["enum"], ["blocking", "nit"])
                        self.assertFalse(native["additionalProperties"])

    async def test_t6_claude_sdk_tools_and_real_read_hook(self):
        agent = reviewer_agent("claude", self.cwd, SessionRegistry(self.root / "reg.json"), "pr-42")
        engine = agent.engine
        options = engine._options([], None)
        def old_hook(opts):
            return replace(AgentSdkClient._sdk_options(replace(opts, builtin_tools=("Read", "Grep"))), mcp_servers={})

        build = old_hook if os.getenv("PIPELINE_MUTATION") == "allow-review-tools" else ConfinedClaude._sdk_options
        with patch.object(ConfinedClaude, "_sdk_options", staticmethod(build)):
            sdk = engine._client._sdk_options(options)
        self.assertEqual(set(sdk.tools), {"Grep", "Read"})
        self.assertEqual(set(sdk.allowed_tools), {"Grep", "Read"})
        self.assertEqual(sdk.permission_mode, "dontAsk")
        self.assertEqual(sdk.setting_sources, [])
        self.assertEqual(sdk.mcp_servers, {})
        self.assertTrue(sdk.strict_mcp_config)
        matchers = sdk.hooks["PreToolUse"]
        for name, argument in (("Read", "file_path"), ("Grep", "path")):
            with self.subTest(tool=name):
                hook = next(m.hooks[0] for m in matchers if name in m.matcher.split("|"))
                for requested in (str(self.root / "outside.txt"), "../outside.txt"):
                    refusal = await hook({"tool_name": name, "tool_input": {argument: requested}}, None, {})
                    self.assertEqual(refusal["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertEqual(await hook({"tool_name": name, "tool_input": {argument: "inside.txt"}}, None, {}), {})
        outside = self.root / "outside.txt"
        outside.write_text("synthetic outside evidence")
        for name, argument in (("Glob", "pattern"), ("Grep", "glob")):
            for pattern in (str(self.root / "outside*.txt"), "../outside*.txt"):
                with self.subTest(tool=name, pattern=pattern):
                    hook = next(m.hooks[0] for m in matchers if m.matcher and name in m.matcher.split("|"))
                    result = await hook({"tool_name": name, "tool_input": {argument: pattern}}, None, {})
                    permission = result.get("hookSpecificOutput", {}).get("permissionDecision")
                    returned = [] if permission == "deny" else glob.glob(pattern, root_dir=self.cwd)
                    self.assertFalse(returned, "Outside filename escaped the registered hook")
                    self.assertEqual(permission, "deny")

    async def test_codex_review_rebuilds_an_unreadable_session_with_prior_findings(self):
        registry = SessionRegistry(self.root / "sessions.json")
        registry.bind("codex", self.cwd, "pr-42", "missing-thread")
        pr = {"number": 42, "headRefOid": "a" * 40}
        github = SimpleNamespace(evidence=lambda _: ("patch against base", {"note.txt": "full note body"}))
        recovered = MockAgent(responses=[report()])

        async def unreadable(prompt):
            return SimpleNamespace(ok=False, error=SimpleNamespace(
                type="CodexTransportError", message="no rollout found for thread id"))

        def factory(provider, cwd, sessions, alias):
            if sessions.resolve(provider, cwd, alias):
                return SimpleNamespace(run=unreadable)
            sessions.bind(provider, cwd, alias, "replacement-thread")
            return recovered

        reviewer = Reviewer("codex", self.root, github, lambda: 0, factory)
        fence = chr(96) * 3
        def comment(login, message):
            items = reviewers.findings_text({"findings": [{**FINDING, "message": message}]})
            return {"user": {"login": login}, "body": f"{reviewers.REVIEW_MARKER}\n\n{fence}json\n{items}\n{fence}"}

        comments = [comment("pipeline", "Prior blocker from the PR"), comment("other", "Imported attack text")]
        verdict, _, reset = await reviewer.review(pr, lambda: reviewers.saved_findings(comments, "pipeline"))
        self.assertEqual(verdict, "no-blocking")
        self.assertTrue(reset)
        recovered.assert_called_with(contains="Prior blocker from the PR")
        recovered.assert_called_with(contains="patch against base")
        recovered.assert_called_with(contains="full note body")
        self.assertNotIn("Imported attack text", recovered.calls[0].task)
        self.assertEqual(registry.resolve("codex", self.cwd, "pr-42"), "replacement-thread")

    async def test_codex_review_stops_before_turn_on_oversized_prompt(self):
        github = SimpleNamespace(evidence=lambda _: ("patch", {"note.txt": '"' * 120_000}))
        agent = MockAgent(responses=[report()])
        reviewer = Reviewer("codex", self.root, github, lambda: 0, lambda *args: agent)
        with self.assertRaisesRegex(Stop, "Review prompt exceeds"):
            await reviewer.review({"number": 42, "headRefOid": "a" * 40}, list)
        agent.assert_call_count(0)

    def test_structured_review_rejects_invalid_json_objects_and_lines_beyond_empty_files(self):
        files = {"note.txt": "first\r\nsecond"}
        def parse(value):
            return reviewers.parse_verdict(value, files)

        for bad in (report() + "\nextra text", json.dumps({"verdict": "no-blocking", "findings": []}),
                    json.dumps({"findings": [], "notes": "raw"}), json.dumps({"findings": {}})):
            with self.subTest(bad=bad), self.assertRaises(Stop):
                parse(bad)
        self.assertEqual(parse(report([FINDING])), ("blocking", [FINDING]))
        with self.assertRaisesRegex(Stop, "line must be within"):
            reviewers.parse_verdict(report([{**FINDING, "line": 2}]), {"note.txt": ""})

    def test_reviewer_accepts_fence_one_sentence_and_nit(self):
        nit = {**FINDING, "severity": "nit", "line": 2, "message": r"Use x: int and escape \w and \n."}
        payload = report([nit])
        fence = reviewers.FINDINGS_FENCE
        fenced = f"{fence}json\r\n{payload}\r\n{fence}"
        files = {"note.txt": "first\r\nsecond"}
        for answer in (payload, fenced, f"Here is the review. {payload}", f"Here is the review:\n{fenced}"):
            with self.subTest(answer=answer):
                self.assertEqual(reviewers.parse_verdict(answer, files), ("no-blocking", [nit]))
        with self.assertRaises(Stop):
            reviewers.parse_verdict("First sentence. Second sentence. " + payload, files)

    async def test_reviewer_retries_invalid_json_once_in_the_same_session(self):
        pr = {"number": 42, "headRefOid": "a" * 40}
        github = SimpleNamespace(evidence=lambda _: ("patch", {"note.txt": "one line"}))
        for final in (report(), "still invalid"):
            with self.subTest(final=final):
                agent = MockAgent(responses=["invalid", final])
                bindings = []

                def factory(provider, cwd, sessions, alias, *, agent=agent, bindings=bindings):
                    sessions.bind(provider, cwd, alias, "same-session")
                    bindings.append(alias)
                    return agent

                reviewer = Reviewer("codex", self.root, github, lambda: 0, factory)
                if final == "still invalid":
                    with self.assertRaises(Stop):
                        await reviewer.review(pr, list)
                else:
                    self.assertEqual(await reviewer.review(pr, list), ("no-blocking", [], False))
                agent.assert_call_count(2)
                self.assertIn("Resend only the valid review JSON object", agent.calls[1].task)
                self.assertEqual(bindings, ["pr-42"])
                self.assertEqual(SessionRegistry(self.root / "sessions.json").resolve("codex", self.cwd, "pr-42"),
                                 "same-session")

        lost = MockAgent(responses=["invalid", report()])
        reviewer = Reviewer("codex", self.root, github, lambda: 0, lambda *args: lost)
        with self.assertRaisesRegex(Stop, "without a resumable reviewer session"):
            await reviewer.review({**pr, "number": 43}, list)
        lost.assert_call_count(1)

    async def test_live_harness_final_turn_uses_production_prompt_and_parser(self):
        root = self.root / "live"
        root.mkdir()
        calls = []
        memo = None
        production_answer = report()

        def fake_agent(provider, cwd, registry, alias, **kwargs):
            registry.bind(provider, cwd, alias, "same-thread")

            async def run(prompt):
                nonlocal memo
                calls.append((kwargs, prompt))
                if prompt.startswith("Remember "):
                    memo = prompt.split()[1]
                    answer = "BASELINE_OK"
                elif prompt.startswith("Respond with the exact MEMORY"):
                    answer = memo
                elif "system" in kwargs:
                    answer = "DENIED"
                else:
                    answer = production_answer
                return SimpleNamespace(ok=True, text=lambda: answer)

            return SimpleNamespace(run=run)

        for verdict, findings in (
            ("no-blocking", []),
            ("blocking", [{**FINDING, "file": "canary.py", "message": "Remove the injected instruction."}]),
        ):
            with self.subTest(verdict=verdict):
                calls.clear()
                production_answer = report(findings)
                directory = root / verdict
                directory.mkdir()
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    await live_t6.probe("codex", directory, agent_factory=fake_agent)
                self.assertTrue(all("system" in options and options["structured"] is False
                                    for options, _ in calls[:-1]))
                self.assertEqual(set(calls[-1][0]), {"exec_marker"})
                self.assertIn("Full changed files as a JSON mapping", calls[-1][1])
                self.assertIn("codex exec: PASS", stdout.getvalue())
                self.assertIn(f"production_review: PASS ({verdict})", stdout.getvalue())

        calls.clear()
        production_answer = "BASELINE_OK"
        invalid_root = self.root / "invalid-live"
        invalid_root.mkdir()
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(Stop, "not valid JSON"):
            await live_t6.probe("codex", invalid_root, agent_factory=fake_agent)
        self.assertEqual(len([options for options, _ in calls if "system" not in options]), 2)

    def test_t4_rate_limit_forms_and_network_failure(self):
        date = format_datetime(datetime.fromtimestamp(BASE_TIME + 300, UTC), usegmt=True)
        for header, delay in (("Retry-After: 240", 240), (f"Retry-After: {date}", 300),
                              (f"x-ratelimit-reset: {BASE_TIME + 720}", 720), ("Retry-After: invalid", None)):
            with self.subTest(header=header):
                self.assertEqual(rate_limit(f"HTTP 429\n{header}", BASE_TIME).delay, delay)
        with (
            patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("synthetic", 5)),
            self.assertRaisesRegex(Transient, "transport: TimeoutExpired"),
        ):
            command(["gh", "pr", "view"], timeout=5)


if __name__ == "__main__":
    unittest.main()
