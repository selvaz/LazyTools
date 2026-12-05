"""Pre-tool denies for standalone Claude writers in native auto mode."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lazytools.code_bridge._approvals import _EDIT_PATH_KEYS, _EDIT_TOOLS, short_branch
from lazytools.code_bridge._coder_actions import Workspace, _git_value, _scope, production_path

if TYPE_CHECKING:
    from claude_agent_sdk import ClaudeAgentOptions

_SEPARATORS = frozenset(";&|\n(){}")
_GIT_REWRITE = {"rebase", "reset", "filter-branch", "filter-repo", "replace", "update-ref"}
_DELETE = {"rm", "rmdir", "remove-item", "del", "rd", "unlink"}
_BRIDGE_LAUNCHES = {"run", "dispatch", "quick", "_worker"}


def _executable(word: str) -> str:
    return word.replace("\\", "/").rsplit("/", 1)[-1].casefold().removesuffix(".exe").removesuffix(".cmd")


def _git_denial(args: list[str], cwd: Path, checkout: Path) -> str | None:
    if not args:
        return None
    verb, *rest = args
    if verb.startswith("-") and set(rest).intersection(_GIT_REWRITE | {"push", "merge", "pull", "commit", "rm"}):
        return "Git writes with global options are outside the auto writer grant."
    if verb in {"merge", "pull"}:
        return "Git merges are outside the auto writer grant."
    if verb in _GIT_REWRITE or (verb == "commit" and "--amend" in rest):
        return "Git history rewrites are outside the auto writer grant."
    if verb == "rm":
        return _delete_denial(rest, cwd, checkout)
    if verb != "push":
        return None

    # An explicit push of the current non-default branch to origin can still
    # reach the existing approval gate. Refspecs, flags and implicit pushes
    # can update a different branch or rewrite a ref.
    if cwd == checkout and len(rest) == 2 and rest[0] == "origin":
        ref = rest[1].removeprefix("refs/heads/")
        try:
            default = Workspace._default_branch(cwd)
            branch = short_branch(_git_value(cwd, "symbolic-ref", "--quiet", "HEAD"))
        except (OSError, subprocess.TimeoutExpired):
            return "The job branch and default branch could not be verified."
        if default and ref == branch and ref.casefold() not in {"main", "master", default.casefold()}:
            return None
    return "Only an explicit push to the job's non-default branch can reach approval."


def _delete_denial(args: list[str], cwd: Path, checkout: Path) -> str | None:
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
            continue
        if options and arg.startswith("-") and "=" not in arg:
            continue
        if any(char in arg for char in "$`*?[]{}~") or _scope(arg, cwd, (checkout,)) in {None, checkout}:
            return "Deletion targets must be literal paths inside the checkout."
    return None


def _shell_denial(command: str, checkout: Path) -> str | None:
    # Inspect literal shell commands in every segment, including newlines.
    # Claude's native classifier still handles ordinary tool decisions.
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|\n(){}<>")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:
        return "The shell command could not be inspected."

    working_dirs = {checkout}
    words: list[str] = []
    for token in (*tokens, "\n"):
        if not token or not set(token) <= _SEPARATORS:
            words.append(token)
            continue
        while words and (words[0] in {"command", "env", "then", "else", "do", "!"} or re.match(r"^\w+=", words[0])):
            words.pop(0)
        if not words:
            continue
        exe, *args = words
        binary = _executable(exe)
        if any(production_path(re.sub(r"^/([A-Za-z])/", r"\1:/", word)) for word in (*words, *map(str, working_dirs))):
            return "Production paths are outside the auto writer grant."
        if binary in {"cd", "pushd"}:
            if len(args) != 1:
                return "Shell directory changes must stay inside the checkout."
            path = args[0]
            if os.name == "nt":
                path = re.sub(r"^/([A-Za-z])/", r"\1:/", path)
            # Later segments can run with the old cwd if a change fails, or
            # when it runs in a subshell. Check targets from either location.
            targets = {_scope(path, cwd, (checkout,)) for cwd in working_dirs}
            if None in targets:
                return "Shell directory changes must stay inside the checkout."
            working_dirs.update(target for target in targets if target is not None)
        if binary == "gh" and args[:2] == ["pr", "merge"]:
            return "Pull request merges are outside the auto writer grant."
        for cwd in working_dirs:
            if binary == "git" and (reason := _git_denial(args, cwd, checkout)):
                return reason
            if binary in _DELETE and (reason := _delete_denial(args, cwd, checkout)):
                return reason
        if (binary == "lazytools-code-bridge" or (
            re.fullmatch(r"py|python(?:\d+(?:\.\d+)?)?", binary) and "-m" in args and "lazytools.code_bridge" in args
        )) and _BRIDGE_LAUNCHES.intersection(args):
            return "A bridge writer cannot launch another bridge job."
        words = []
    return None


def with_auto_denies(sdk: ClaudeAgentOptions) -> ClaudeAgentOptions:
    """Append a deny-only hook so explicit asks and the classifier cannot override it."""
    from claude_agent_sdk import HookMatcher

    checkout = Path(sdk.cwd or ".").resolve()

    async def enforce_denies(data: dict[str, Any], _tool_id: str | None, _context: Any) -> dict[str, Any]:
        arguments = data.get("tool_input") or {}
        tool = data.get("tool_name")
        reason = None
        if tool == "Bash" and isinstance(command := arguments.get("command"), str):
            reason = _shell_denial(command, checkout)
        elif tool in _EDIT_TOOLS and any(
            production_path(path) or production_path(str((checkout / path).resolve()))
            for key in _EDIT_PATH_KEYS if isinstance(path := arguments.get(key), str)
        ):
            reason = "Production paths are outside the auto writer grant."
        if reason is None:
            return {}
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason,
        }}

    hooks = dict(sdk.hooks or {})
    match = "|".join(("Bash", *sorted(_EDIT_TOOLS)))
    hooks["PreToolUse"] = [*hooks.get("PreToolUse", ()), HookMatcher(matcher=match, hooks=[enforce_denies])]
    return replace(sdk, hooks=hooks)
