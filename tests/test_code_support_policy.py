"""Focused launch-policy regressions for local code-support connectors."""

from dataclasses import replace

from lazybridge.engines.codex.app_server import CodexAppServerClient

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
