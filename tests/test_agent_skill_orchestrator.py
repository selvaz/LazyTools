"""The bundled ``orchestrator`` agent skill: installable, and naming only tools and commands that exist."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from lazytools.skills.agent_skills import agent_skill_path, install_agent_skill, list_agent_skills, skill_metadata

SKILL_DIR = agent_skill_path("orchestrator").parent
# Tool names served only by a dedicated task-principal host, not the ordinary orchestration server.
TASK_HOST_TOOLS = {"tasks_next_ready", "tasks_claim", "tasks_complete", "tasks_route_clear",
                   "approvals_pending", "approvals_decide", "tasks_queue_metrics"}
# Words with a tool prefix that are config keys, arguments or placeholders.
NOT_TOOLS = {"dispatch_launch_mode", "projects_store_db", "projects_task_principal", "projects_xxx", "pr_url"}
TOOL_NAME = re.compile(
    r"\b((?:projects|bridge|dispatch|pr|lessons|receipts|code_bridge|code_sessions)_[a-z_]+|capabilities_search)\b"
)
CLI_NAME = re.compile(r"lazytools-code-bridge ([a-z][a-z-]+)")


def _skill_text() -> str:
    """Every skill file, without the Gaps section (it names tools that do not exist yet, on purpose)."""
    parts = []
    for path in sorted(SKILL_DIR.rglob("*.md")):
        text = path.read_text(encoding="utf-8")
        parts.append(text.split("## Gaps", 1)[0])
    return "\n".join(parts)


def test_orchestrator_skill_is_bundled_with_references() -> None:
    assert "orchestrator" in list_agent_skills()
    assert skill_metadata("orchestrator")["name"] == "orchestrator"
    names = {path.name for path in (SKILL_DIR / "references").glob("*.md")}
    assert {"equivalence.md", "tools-and-commands.md", "tickets-and-autonomy.md", "lessons.md"} <= names


def test_install_copies_the_references(tmp_path: Path) -> None:
    target = install_agent_skill("orchestrator", tmp_path)
    assert target == tmp_path / "orchestrator" / "SKILL.md"
    assert (tmp_path / "orchestrator" / "references" / "equivalence.md").is_file()
    with pytest.raises(FileExistsError):
        install_agent_skill("orchestrator", tmp_path)
    assert install_agent_skill("orchestrator", tmp_path, overwrite=True) == target


def test_skill_names_only_served_orchestration_tools(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from lazytools.mcp_server.providers import ORCHESTRATION_PROVIDERS, default_providers
    from lazytools.mcp_server.server import expand_tools

    monkeypatch.setenv("LAZYTOOLS_PROJECTS_TOOLS", "full")
    monkeypatch.setenv("LAZYTOOLS_PROJECTS_STORE_DB", str(tmp_path / "projects.sqlite"))
    monkeypatch.setenv("LAZYTOOLS_CODE_ROOT", str(tmp_path))
    served = set(expand_tools(default_providers(list(ORCHESTRATION_PROVIDERS), allow_write=True), read_only=False))
    named = set(TOOL_NAME.findall(_skill_text())) - TASK_HOST_TOOLS - NOT_TOOLS
    assert named, "the pattern found no tool names"
    assert named <= served, sorted(named - served)


def test_skill_names_only_existing_cli_commands() -> None:
    from lazytools.code_bridge import cli

    parser = cli.build_parser()
    subcommands = next(action for action in parser._actions if action.__class__.__name__ == "_SubParsersAction")
    named = set(CLI_NAME.findall(_skill_text()))
    assert named <= set(subcommands.choices), sorted(named - set(subcommands.choices))


def test_skill_preserves_mcp_task_inspection_and_revision_lookup() -> None:
    text = _skill_text()
    assert 'projects_get_task(P, task_id)' in text
    assert 'before dispatch' in text
    assert 'MCP `projects_get_task`' in text
    assert 'in MCP, or the Python board read (section 2 step 5)' in text


def test_plan_verification_describes_mcp_task_reads() -> None:
    skill = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    verification = skill.split("5. Confirm what was stored", 1)[1].split("\n6.", 1)[0]
    assert "projects_get_task(P, task_id)" in verification
    assert "MCP alone cannot read" not in verification
    assert "Gap G6" not in verification
