"""Recognize bridge and provider launch commands in native tool requests."""

from __future__ import annotations

import re
import shlex

JOB_ENV = "LAZYTOOLS_CODE_BRIDGE_PARENT_JOB"
DENIAL = "Nested bridge and cloud launches are blocked inside a bridge job. Read the code or use tests instead."
LAUNCH_COMMANDS = frozenset({"run", "dispatch", "quick", "apply", "cloud", "cloud-sync", "resync"})
READ_COMMANDS = frozenset({"status", "jobs", "result", "models"})
_SEPARATORS = ";&|(){}\n`"
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "fish", "powershell", "pwsh", "cmd"}
_PREFIXES = {"env", "command", "exec", "nohup", "time", "if", "then", "elif", "else", "do", "!"}
_PYTHON = re.compile(r"(?:python(?:\d+(?:\.\d+)?)?w?|pyw?)\Z")


def _binary(word: str) -> str:
    basename = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for extension in (".exe", ".cmd", ".bat", ".ps1"):
        if basename.endswith(extension):
            return basename.removesuffix(extension)
    return basename


def bridge_arguments(argv: list[str]) -> list[str] | None:
    """The subcommand and arguments for a bridge executable or Python module invocation."""
    if not argv:
        return None
    name = _binary(argv[0])
    if name == "lazytools-code-bridge":
        return argv[1:]
    if _PYTHON.fullmatch(name):
        for i, word in enumerate(argv[1:], 1):
            if word == "-m":
                if argv[i + 1:i + 2] == ["lazytools.code_bridge"]:
                    return argv[i + 2:]
                break
            if not word.startswith("-") or word in {"-c", "--"}:
                break
    return None


def help_requested(args: list[str]) -> bool:
    return "--help" in args or "-h" in args


def blocks_bridge_args(args: list[str]) -> bool:
    if not args or help_requested(args):
        return False
    return (args[0] in LAUNCH_COMMANDS or args[:2] == ["cloud-preflight", "probe"]
            or (args[0] == "models" and "--probe-claude" in args))


def _blocks_segment(argv: list[str], depth: int) -> bool:
    while argv and (
        re.match(r"^[A-Za-z_]\w*=", argv[0]) or _binary(argv[0]) in _PREFIXES
    ):
        argv = argv[1:]
    if not argv:
        return False
    if (args := bridge_arguments(argv)) is not None:
        return blocks_bridge_args(args)
    name = _binary(argv[0])
    if name == "codex" and any(argv[i:i + 2] == ["cloud", "exec"] for i in range(1, len(argv))):
        return True
    if name == "claude" and any(arg == "--cloud" or arg.startswith("--cloud=") for arg in argv[1:]):
        return True
    if name in _SHELLS and depth < 8:
        for i, arg in enumerate(argv[:-1]):
            if arg.lower() in {"-command", "-c", "-lc", "-cl", "/c", "/k"}:
                payload = argv[i + 1]
                if name in {"powershell", "pwsh", "cmd"} and i + 2 < len(argv):
                    payload = shlex.join(argv[i + 1:])
                return blocks_command(payload, depth=depth + 1)
    return False


def blocks_command(command: str, *, depth: int = 0) -> bool:
    # Scan executable positions. Quoted data passed to an ordinary command
    # (e.g. echo) is distinct from a literal payload passed to a shell.
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.escape = ""  # Keep Windows executable paths intact.
    segment: list[str] = []
    try:
        for word in lexer:
            if word and all(char in _SEPARATORS for char in word):
                if _blocks_segment(segment, depth):
                    return True
                segment = []
            else:
                segment.append(word)
    except ValueError:
        pass  # The normal approval policy still handles malformed syntax.
    return _blocks_segment(segment, depth)
