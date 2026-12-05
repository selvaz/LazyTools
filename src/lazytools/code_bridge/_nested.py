"""Best-effort early refusal for recognizable launch commands in tool requests.

The bridge CLI enforces its launch policy using the inherited job marker.
The scanner covers ordinary shell syntax and can miss indirect launches.
"""

from __future__ import annotations

import re
import shlex
from collections import deque

JOB_ENV = "LAZYTOOLS_CODE_BRIDGE_PARENT_JOB"
DENIAL = "Nested bridge and cloud launches are blocked inside a bridge job. Read the code or use tests instead."
LAUNCH_COMMANDS = frozenset({"run", "dispatch", "quick", "apply", "cloud", "cloud-sync", "resync"})
READ_COMMANDS = frozenset({"status", "jobs", "result", "models"})
_SEPARATORS = ";&|()\n`"
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "fish", "powershell", "pwsh", "cmd"}
_PREFIXES = {"env", "command", "exec", "nohup", "time", "if", "then", "elif", "else", "do", "!", "{"}
_PYTHON = re.compile(r"(?:python(?:\d+(?:\.\d+)?)?w?|pyw?)\Z")
_REDIRECT = re.compile(r"(?:[0-9]+)?(<<<|<<-?|<>|<&|>>|>\||>&|[<>])|(&>>?)")
_WORD_PART = re.compile(
    r"""(?P<single>'[^']*')|(?P<double>"(?:\\.|[^"\\])*")"""
    r"""|(?P<escape>\\(?:\r?\n|.))|(?P<plain>[^ \t\r\n;&|()<>`'"\\]+)""",
)
_DOUBLE_ESCAPE = re.compile(r"""\\(?:\r?\n|(["\\$`]))""")
_HEREDOC_QUOTING = re.compile(r"""['"]|\\(?!\r?\n)""")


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


def _read_word(command: str, start: int, *, delimiter: bool) -> tuple[str, int]:
    """Consume one shell word, including any quoted or escaped parts."""
    parts = []
    end = start
    while match := _WORD_PART.match(command, end):
        part = match[0]
        if match.lastgroup == "single":
            part = part[1:-1]
        elif match.lastgroup == "double":
            part = _DOUBLE_ESCAPE.sub(r"\1", part[1:-1])
        elif match.lastgroup == "escape":
            if part.endswith("\n"):
                part = ""
            elif delimiter or not part[1].isalnum():
                part = part[1:]
            # Keep backslashes in Windows executable paths.
        parts.append(part)
        end = match.end()
    return "".join(parts), end


def _skip_heredocs(command: str, start: int, heredocs: deque[tuple[str, bool, bool]]) -> int:
    """Skip the bodies queued on a command line in redirection order."""
    while heredocs:
        delimiter, strip_tabs, quoted = heredocs.popleft()
        parts: list[str] = []
        while start < len(command):
            end = command.find("\n", start)
            if end < 0:
                end = len(command)
            content = command[start:end].removesuffix("\r")
            start = end + 1
            # Bash joins an escaped newline in an unquoted heredoc before
            # comparing the logical line to the delimiter.
            if not quoted and (len(content) - len(content.rstrip("\\"))) % 2:
                parts.append(content[:-1])
                continue
            parts.append(content)
            line = "".join(parts)
            parts.clear()
            if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                break
    return start


def blocks_command(command: str, *, depth: int = 0) -> bool:
    """Scan command positions and resume after comments and heredoc delimiters."""
    segment: list[str] = []
    heredocs: deque[tuple[str, bool, bool]] = deque()
    redirect: str | None = None
    i = 0
    while i < len(command):
        char = command[i]
        if char in " \t\r":
            i += 1
        elif command.startswith(("\\\n", "\\\r\n"), i):
            i += 3 if command[i + 1] == "\r" else 2
        elif char == "#":
            # We only enter this branch between words. Leave the line break
            # for the command separator and any queued heredocs.
            end = command.find("\n", i)
            i = len(command) if end < 0 else end
        elif match := _REDIRECT.match(command, i):
            redirect = match[1] or match[2]
            i = match.end()
        elif char in _SEPARATORS:
            if _blocks_segment(segment, depth):
                return True
            segment = []
            redirect = None
            i += 1
            if char == "\n" and heredocs:
                i = _skip_heredocs(command, i, heredocs)
        else:
            is_heredoc = redirect in {"<<", "<<-"}
            word, end = _read_word(command, i, delimiter=is_heredoc)
            if end == i:
                return False  # Incomplete syntax falls through to the ordinary approval policy.
            if is_heredoc:
                quoted = _HEREDOC_QUOTING.search(command, i, end) is not None
                heredocs.append((word, redirect == "<<-", quoted))
            elif redirect is None:
                segment.append(word)
            redirect = None
            i = end
    return _blocks_segment(segment, depth)
