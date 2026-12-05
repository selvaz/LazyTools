"""Focused launch-policy regressions for local code-support connectors."""

import json
from dataclasses import replace
from datetime import UTC, datetime

from lazybridge.engines.codex.app_server import CodexAppServerClient, codex_executable
from lazybridge.engines.codex.policy_launch import runtime_revision
from lazybridge.policy import TaskGrant, policy_scope, resolve
from lazybridge.policy.codex_admission import LAUNCH_PATH, REQUIRED_PROBES

from lazytools.connectors.code_support._policy import local_launch, native_client


def test_read_only_codex_launch_keeps_shell_and_scopes_web(tmp_path, monkeypatch):
    """Codex needs its sandboxed shell to turn the ``read`` grant into file access."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    monkeypatch.delenv("LAZYTOOLS_CODE_BRIDGE_CODEX_RELEASE_REPORT", raising=False)
    monkeypatch.delenv("LAZYTOOLS_CODE_BRIDGE_PROFILES", raising=False)
    monkeypatch.setenv("CODEX_BIN", "/bin/true")

    review = local_launch("codex_code_review", "codex", workspace)
    consultation = local_launch("codex_ask", "codex", workspace, web=True)
    for launch in (review, consultation):
        selected = native_client("codex", launch)
        client = selected.get("client", CodexAppServerClient())
        sandbox = launch.compiled["config_overrides"]["sandbox_mode"]
        command = client._spawn_command((f'sandbox_mode="{sandbox}"',))
        assert "features.shell_tool=false" not in command
        assert 'sandbox_mode="read-only"' in command

    # Reviews stay offline, while consultations receive web only when their
    # launch request includes the web tool grant.
    assert review.compiled["config_overrides"]["web_search"] == "disabled"
    assert consultation.compiled["config_overrides"]["web_search"] == "live"

    no_read = replace(review, policy=replace(review.policy, tool_classes=frozenset()))
    disabled = native_client("codex", no_read)["client"]
    assert "features.shell_tool=false" in disabled._spawn_command(())


def test_governed_codex_consultations_stay_offline(tmp_path, monkeypatch):
    """Governance must narrow a consultation instead of denying its launch."""
    workspace = tmp_path / "repo"
    workspace.mkdir()
    report = tmp_path / "codex-release.json"
    document = resolve("read", TaskGrant(workspace, {"tool_classes": ("read",)}, "off", "local"))
    report.write_text(json.dumps({
        "schema": 1,
        "launch_path": LAUNCH_PATH,
        "runtime_revision": runtime_revision(codex_executable()),
        "policy_version": document.version,
        "policy_revision": document.revision,
        "checked_at": datetime.now(UTC).isoformat(),
        "matrix": [{
            "profile": "read",
            "network": "off",
            "status": "green",
            "tool_classes": ["read"],
            "probes": {probe: {"passed": True} for probe in REQUIRED_PROBES},
        }],
    }), encoding="utf-8")
    monkeypatch.setenv("LAZYTOOLS_CODE_BRIDGE_CODEX_RELEASE_REPORT", str(report))
    monkeypatch.delenv("LAZYTOOLS_CODE_BRIDGE_PROFILES", raising=False)

    without_parent = local_launch("codex_ask", "codex", workspace, web=True)
    assert without_parent.receipt
    assert without_parent.policy.network == "off" and "web" not in without_parent.policy.tools
    assert without_parent.compiled["config_overrides"]["web_search"] == "disabled"

    parent = resolve(
        "read", TaskGrant(workspace, {"tool_classes": ("read",), "tools": ("web",)}, "on", "local")
    )
    with policy_scope(parent):
        with_parent = local_launch("codex_ask", "codex", workspace, web=True)
    assert with_parent.receipt
    assert with_parent.policy.network == "off" and "web" not in with_parent.policy.tools
    assert with_parent.compiled["config_overrides"]["web_search"] == "disabled"
