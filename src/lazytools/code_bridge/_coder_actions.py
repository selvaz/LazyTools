"""Describe confined native requests to the approval queue."""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from lazybridge.engines.coding import ApprovalRequest
from lazybridge.ext.approval import split_command
from lazybridge.policy import CardAction

from lazytools.code_bridge import _readonly
from lazytools.code_bridge._approvals import (
    _EDIT_PATH_KEYS,
    _EDIT_TOOLS,
    _tokenize,
    is_simple_git_add,
    pr_create_grantable,
    protected_write_path,
    push_grantable,
    short_branch,
)

_GH_READS = {
    ("gh", "pr", "view"), ("gh", "pr", "list"), ("gh", "run", "list"), ("gh", "run", "view"), ("gh", "api"),
}
_READS = tuple(rule.command for rule in _readonly.packaged_policy() if rule.command[0] != "gh" or rule.command in _GH_READS)
_GIT_METADATA = {
    ("rev-parse", "--git-common-dir"),
    ("rev-parse", "--path-format=absolute", "--git-common-dir"),
    ("worktree", "list"),
    ("worktree", "list", "--porcelain"),
}
_PYTHON_MODULES = {"compileall", "pytest", "ruff", "mypy", "unittest", "venv"}
COMMANDS = tuple(dict.fromkeys((
    *_READS, ("git", "worktree"), ("git", "add"), ("git", "commit"),
    *(("python", "-m", module) for module in sorted(_PYTHON_MODULES)),
    ("python", "-c"), ("python3", "-c"),
    ("rm",), ("remove-item",), ("mkdir",), ("bridge-edit",),
)))

_POWERSHELL = re.compile(
    r'(?:"C:/+Windows/+System32/+WindowsPowerShell/+v1\.0/+powershell\.exe"'
    r'|C:/+Windows/+System32/+WindowsPowerShell/+v1\.0/+powershell\.exe'
    r'|"C:/+Program Files/+PowerShell/+7/+pwsh\.exe"|powershell(?:\.exe)?|pwsh(?:\.exe)?)'
    r'(?:(?: +-(?:NoProfile|NonInteractive|NoLogo)))* +-(?:Command|c) +(.+)', re.IGNORECASE | re.DOTALL,
)
_CMD = re.compile(r'(?:(?:C:/+Windows/+System32/+)?cmd\.exe|"C:/+Windows/+System32/+cmd\.exe") +/c +(.+)', re.IGNORECASE)
_SHELL_PAYLOAD = re.compile(r"""(?:'([^']+)'|"([^"]+)")""")
_SHELL_BINARIES = {"powershell", "pwsh", "cmd", "sh", "bash", "dash", "zsh", "ksh", "fish"}
_POWERSHELL_EXIT_GUARD = re.compile(
    r"[ \t]*if[ \t]*\([ \t]*\$LASTEXITCODE[ \t]+-ne[ \t]+0[ \t]*\)[ \t]*"
    r"\{[ \t]*exit[ \t]+\$LASTEXITCODE[ \t]*\}[ \t]*",
    # ASCII-only case folding: Unicode lookalikes (U+017F, U+0131) must not match.
    re.IGNORECASE | re.ASCII,
)
_POWERSHELL_VERTICAL_SPACE = re.compile(r''''[^']*'|"[^"]*"|([\x0b\x0c\x1c-\x1e\x85\u2028\u2029])''')
_SHELL_META = re.compile(r'[;&|<>()`$%!^*?\[\]{}"\x00-\x1f\x7f]')
_GIT_FORMAT_COMMANDS = {("git", subcommand) for subcommand in ("log", "show", "status", "diff", "rev-parse")}
_GIT_FORMAT_OPTIONS = ("--format=", "--pretty=", "--date=")
# Trailing `> file`, `>> file`, `2> file` and `2>&1`. The targets hold no quotes,
# so a match cannot start inside a quoted argument that is closed later.
_REDIRECTS = re.compile(r"(?: +(?:2>&1|[12]?>>? *[A-Za-z0-9_./:=+-]+))+ *$")
_REDIRECT = re.compile(r"2>&1|([12]?>>?) *([A-Za-z0-9_./:=+-]+)")
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", re.IGNORECASE)
_GIT_EXEC_CONFIG = (
    r"^(core\.(hookspath|fsmonitor)|diff\.(external|.+\.(command|textconv))|"
    r"filter\..+\.(clean|smudge|process)|lfs\.storage|commit\.gpgsign|maintenance\.prefetch\.enabled)$"
)
_GIT_MERGE_CONFIG = (
    # pull.twohead / pull.octopus set the default merge strategy, which can run an external git-merge-<name>.
    r"^(merge\.(.+\.driver|autostash|renormalize|verifysignatures)|branch\..+\.mergeoptions|"
    r"pull\.(twohead|octopus)|core\.editor|submodule\.recurse|extensions\.partialclone|remote\..+\.promisor)$"
)
_GIT_MERGE_HOOKS = {"pre-merge-commit", "post-merge"}
# Git LFS installs these same filters at system or global scope on any OS.
_GIT_LFS_DEFAULTS = {
    "filter.lfs.clean": "git-lfs clean -- %f",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.process": "git-lfs filter-process",
}
_GIT_HOOKS = {
    "post-checkout", "post-index-change", "pre-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "reference-transaction", "pre-auto-gc",
}
_SENSITIVE_ADD_NAMES = ("*.jks", "id_*", "*credential*")
# Verification in the job checkout: read-only inspection and the Python checkers.
# Removal inside the job temp dir joins the class in Workspace.classify.
_CHECKS = (
    *(command for command in _READS if command[0] != "gh"),
    ("python", "--version"), ("python", "-m", "compileall"), ("python", "-m", "pytest"),
    ("python", "-m", "ruff"), ("python", "-m", "mypy"), ("python", "-m", "unittest"),
)

# The command prefixes describe candidate effects. Workspace checks still
# have to establish the actual paths, branch and argument restrictions.
TICKET_COMMANDS: dict[str, tuple[tuple[str, ...], ...]] = {
    "git_local": (("git", "add"), ("git", "commit"), ("git", "merge")),
    "git_push_job_branch": (("git", "push"),),
    "gh_pr_create": (("gh", "pr", "create"),),
    "gh_pr_merge": (("gh", "pr", "merge"),),
    "push_default_branch": (("git", "push"),),
    "delete_files": (("rm",), ("remove-item",), ("git", "rm")),
    "checkout_local": (("rm",), ("remove-item",), ("git", "rm"), ("git", "restore"), ("git", "checkout")),
    "package_install": (
        ("pip", "install"), ("python", "-m", "pip", "install"), ("python", "-I", "-m", "pip", "install"),
        ("npm", "install"),
    ),
    "network_other": (
        ("git", "ls-remote"), ("git", "fetch"), ("git", "clone"), *sorted(_GH_READS), ("curl",),
        ("python", "-c"), ("python3", "-c"),
    ),
    "production_task": (("schtasks",), ("start-scheduledtask",)),
    "payment_or_external_post": (("gh", "pr", "comment"), ("gh", "issue", "comment"), ("gh", "issue", "create")),
    # After delete_files, so rm and Remove-Item classify there unless every target is in the temp dir.
    "checks_in_checkout": (*_CHECKS, ("python", "-c"), ("python3", "-c"), ("rm",), ("remove-item",)),
    "edit_in_checkout": (("bridge-edit",),),
    "workspace_tools": tuple(command for command in COMMANDS if command[0] not in {"gh", "python"} and command not in {
        ("git", "add"), ("git", "commit"), ("rm",), ("remove-item",), ("bridge-edit",), *_CHECKS,
    }),
    "unknown": (),
}
NETWORK_CLASSES = {"git_push_job_branch", "gh_pr_create", "gh_pr_merge", "push_default_branch",
                   "package_install", "network_other", "payment_or_external_post"}
OWNER_CLASSES = {"unknown", "payment_or_external_post"}
_PRODUCTION_PATH = re.compile(
    r"(?:(?:^|=)[A-Za-z]:/ProgramData(?:/|$)|(?:^|[/=])(?:production|prod)(?:[/.-]|$)|(?:^|/)\.env\.production$)",
    re.IGNORECASE,
)


def ticket_class(
    command: str, *, job_branch: str | None = None, default_branch: str | None = None, powershell: bool = False,
) -> str:
    """Classify one command. Unrecognized syntax stays with the owner."""
    parsed = _args(command, powershell=powershell, normalize_windows_paths=True, allow_redirects=True)
    if parsed is None:
        return "unknown"
    argv, redirects, _ = parsed
    return _ticket_class(argv, redirects, job_branch, default_branch)


def _ticket_class(
    argv: list[str], redirects: list[tuple[str, str]], job_branch: str | None, default_branch: str | None,
) -> str:
    kind = _argv_class(argv, (*argv, *(target for _, target in redirects)), job_branch, default_branch)
    # Only verification commands may redirect their output (into the job's own directories).
    return "unknown" if redirects and kind not in {"checks_in_checkout", "network_other", "production_task"} else kind


def production_path(path: str) -> bool:
    return bool(_PRODUCTION_PATH.search(path.replace("\\", "/")))


def _public_https_url(value: str) -> bool:
    """Accept a literal HTTPS URL with a public DNS hostname and no credentials."""
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return False
        return (
            parsed.scheme == "https" and parsed.username is None and parsed.password is None
            and "." in host and not host.startswith(".") and not host.endswith(".")
            and re.fullmatch(r"[A-Za-z0-9.-]+", host) is not None
            and host.casefold() != "localhost" and parsed.port in {None, 443}
        )
    except ValueError:
        return False


def _curl_get(argv: list[str]) -> bool:
    """Recognize curl invocations that can only perform a read-only HTTPS GET."""
    # Curl reads user and system configuration unless -q is the very first
    # option.  Later occurrences are too late to suppress those files.
    if argv[1:2] != ["-q"]:
        return False
    urls = []
    index = 2
    while index < len(argv):
        arg = argv[index]
        if arg in {"-s", "--silent", "-S", "--show-error", "-i", "--include"}:
            index += 1
        elif arg in {"-m", "--max-time", "-A", "--user-agent", "-o", "--output"}:
            if index + 1 >= len(argv):
                return False
            # Output paths are checked by Workspace; headers and uploads are deliberately absent.
            index += 2
        elif arg.startswith("-"):
            return False
        else:
            urls.append(arg)
            index += 1
    return len(urls) == 1 and _public_https_url(urls[0])


_PYTHON_HTTPS_GET = re.compile(
    r"import urllib\.request; ?print\(urllib\.request\.urlopen\(['\"](https://[^'\"]+)['\"]\)"
    r"\.read\(\)(?:\.decode\(\))?\)"
)


def _python_https_get(argv: list[str]) -> bool:
    if len(argv) != 3 or argv[1] != "-c":
        return False
    match = _PYTHON_HTTPS_GET.fullmatch(argv[2])
    return match is not None and _public_https_url(match[1])


_PYTHON_LOCAL_READ = re.compile(
    r"(?:from pathlib import Path; ?print\(Path\(['\"]([A-Za-z0-9_./-]+)['\"]\)\.read_text\(\)\)"
    r"|print\(open\(['\"]([A-Za-z0-9_./-]+)['\"]\)\.read\(\)\))"
)


def _argv_class(
    argv: list[str], paths: tuple[str, ...], job_branch: str | None, default_branch: str | None,
) -> str:
    binary = argv[0].replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")
    if binary == "python3":
        binary = "python"
    words = (binary, *argv[1:])
    if any(production_path(path) for path in paths):
        return "production_task"
    if words[:2] == ("git", "push"):
        if len(words) != 4 or words[2] != "origin":
            return "unknown"
        branch = words[3].removeprefix("refs/heads/")
        if branch.lower() in {"main", "master"} or branch == default_branch:
            return "push_default_branch"
        return "git_push_job_branch" if branch == job_branch else "unknown"
    if words[:2] == ("gh", "api") and not any(
        rule.command == ("gh", "api") and rule.matches(list(words)) for rule in _readonly.packaged_policy()
    ):
        return "payment_or_external_post"
    if binary == "curl":
        return "network_other" if _curl_get(list(words)) else "payment_or_external_post"
    if binary == "python" and _python_https_get(list(words)):
        return "network_other"
    if binary == "python" and len(words) == 3 and words[1] == "-c" and _PYTHON_LOCAL_READ.fullmatch(words[2]):
        return "checks_in_checkout"
    if binary in {"stripe", "paypal", "send-mailmessage"}:
        return "payment_or_external_post"
    for kind, prefixes in TICKET_COMMANDS.items():
        if kind == "edit_in_checkout":
            continue  # Synthetic card action, never a shell command.
        if any(words[:len(prefix)] == prefix for prefix in prefixes):
            return kind
    return "unknown"


def _unwrap(
    command: str, *, powershell: bool, normalize_windows_paths: bool = False,
) -> tuple[str, Literal["powershell", "cmd"] | None] | None:
    """Unwrap at most one literal Windows shell invocation."""
    command = command.strip(" ")
    shell: Literal["powershell", "cmd"] | None = None
    if powershell:
        # Backslashes are path separators in PowerShell, but escapes in Bash.
        windows = command.replace("\\", "/").removeprefix("& ").lstrip(" ")
        wrapper = _POWERSHELL.fullmatch(windows)
        if wrapper is None:
            wrapper = _CMD.fullmatch(windows)
        if wrapper:
            if re.search(r"""\\['"]""", command):
                return None
            shell = "cmd" if wrapper.re is _CMD else "powershell"
            command = wrapper[1]
            if payload := _SHELL_PAYLOAD.fullmatch(command):
                command = payload[1] or payload[2]
                # cmd does not treat single quotes as quoting, and has its
                # own rules for stripping double quotes after /c.
                if shell == "cmd" and ("'" in command or '"' in command):
                    return None
            elif "'" in command or _SHELL_META.search(command.replace("%", "") if shell == "powershell" else command):
                return None
            if shell == "powershell":
                command = command.strip(" ").removeprefix("& ")
        elif os.name == "nt" or normalize_windows_paths:
            command = windows
    return command.strip(" "), shell


def _git_format_percents(argv: list[str]) -> bool:
    command = tuple(argv[:2])
    if command not in _GIT_FORMAT_COMMANDS or not any(
        rule.command == command and rule.matches(argv) for rule in _readonly.packaged_policy()
    ):
        return False
    # Only --date also accepts a separate value. After --, Git takes pathspecs.
    paths_only = False
    for index, arg in enumerate(argv[2:], start=2):
        if arg == "--":
            paths_only = True
        if "%" in arg and (paths_only or not (arg.startswith(_GIT_FORMAT_OPTIONS) or argv[index - 1] == "--date")):
            return False
    return True


def _args(
    command: str, *, powershell: bool, normalize_windows_paths: bool = False, allow_redirects: bool = False,
) -> tuple[list[str], list[tuple[str, str]], Literal["powershell", "cmd"] | None] | None:
    """Parse a direct command or one literal Windows shell invocation."""
    unwrapped = _unwrap(command, powershell=powershell, normalize_windows_paths=normalize_windows_paths)
    if unwrapped is None:
        return None
    command, shell = unwrapped
    redirects: list[tuple[str, str]] = []
    if allow_redirects and (tail := _REDIRECTS.search(command)):
        redirects.extend((m[1], m[2]) for m in _REDIRECT.finditer(tail[0]) if m[1])
        command = command[:tail.start()]
    # The shared tokenizer intentionally rejects quote characters inside a
    # quoted value. These two complete, literal Python forms are narrower than
    # general shell syntax and are validated again by Workspace below.
    python_literal = re.fullmatch(r'([^ ]*python(?:3|\.exe)?) +-c +"(.+)"', command, re.IGNORECASE)
    if python_literal and (
        _PYTHON_LOCAL_READ.fullmatch(python_literal[2]) or _PYTHON_HTTPS_GET.fullmatch(python_literal[2])
    ) and not any(character in python_literal[2] for character in ("$", "`", "\\")):
        return [python_literal[1], "-c", python_literal[2]], redirects, shell
    source_caret = "__LAZYTOOLS_SOURCE_CARET__"
    protected = re.sub(
        r"(?<=--source=)([A-Za-z0-9_./~+-]*)\^([A-Za-z0-9_./~^+-]*)",
        lambda match: match[1] + source_caret + match[2], command,
    )
    words = _tokenize(protected, allow_percent=shell != "cmd")
    if not words:
        return None
    tokens = [word.text for word in words]
    allow_percent = "%" in command and shell != "cmd" and _git_format_percents(tokens)
    python_code = len(tokens) == 3 and tokens[1] == "-c" and (
        _PYTHON_HTTPS_GET.fullmatch(tokens[2]) is not None
        or re.fullmatch(
            r"from pathlib import Path; ?print\(Path\(['\"][A-Za-z0-9_./-]+['\"]\)\.read_text\(\)\)",
            tokens[2],
        ) is not None
        or re.fullmatch(r"print\(open\(['\"][A-Za-z0-9_./-]+['\"]\)\.read\(\)\)", tokens[2]) is not None
    )
    if any(
        _SHELL_META.search(token.replace("%", "") if allow_percent else token)
        and not re.fullmatch(r"--source=[A-Za-z0-9_./~^+-]+", token)
        and not (python_code and index == 2)
        for index, token in enumerate(tokens)
    ):
        return None
    argv = [token.replace(source_caret, "^") for token in tokens]
    if shell and argv[0].rsplit("/", 1)[-1].casefold().removesuffix(".exe") in _SHELL_BINARIES:
        return None
    return argv, redirects, shell


def compound_requests(request: ApprovalRequest, checkout: Path) -> list[ApprovalRequest] | None:
    """Split supported compounds and confine directory changes to the checkout."""
    command = request.arguments.get("command")
    if not isinstance(command, str) or (request.kind != "command" and request.name != "Bash"):
        return None
    if request.kind == "command" and (request.raw.get("command") != command or any(
        request.raw.get(key) for key in ("additionalPermissions", "proposedNetworkPolicyAmendment")
    )):
        return None
    unwrapped = _unwrap(command, powershell=request.provider == "codex")
    if unwrapped is None:
        return None
    text, shell = unwrapped
    # cmd.exe has different command and quoting semantics.
    if shell == "cmd":
        return None
    if request.provider == "codex" and any(match[1] for match in _POWERSHELL_VERTICAL_SPACE.finditer(text)):
        return None
    if shell == "powershell":
        # Only LF and CRLF delimit guard lines in PowerShell. Other vertical
        # whitespace must not create segments that the shell would not execute.
        lines = re.split(r"\r?\n", text)
        text = "\n".join(
            line for index, line in enumerate(lines)
            if not (0 < index < len(lines) - 1 and _POWERSHELL_EXIT_GUARD.fullmatch(line))
        )
    # LazyBridge's conservative splitter rejects every semicolon, including the
    # one inside the two narrowly parsed Python snippets accepted by `_args`.
    python_semicolon = "__LAZYTOOLS_PYTHON_SEMICOLON__"
    split_text = text.replace("from pathlib import Path; print(", f"from pathlib import Path{python_semicolon} print(")
    split_text = split_text.replace("import urllib.request; print(", f"import urllib.request{python_semicolon} print(")
    split = split_command(split_text)
    if split is None or len(split.segments) < 2:
        return None
    cwd = _scope(request.cwd or str(checkout), checkout, (checkout,))
    if cwd is None or not cwd.is_dir():
        return None
    result = []
    for index, segment in enumerate(split.segments):
        segment_command = segment.command.replace(python_semicolon, ";")
        parsed = _args(segment_command, powershell=request.provider == "codex", allow_redirects=True)
        if parsed is None:
            return None
        argv, redirects, nested = parsed
        if nested or (shell and argv[0].rsplit("/", 1)[-1].casefold().removesuffix(".exe") in _SHELL_BINARIES):
            return None
        if argv[0].casefold() in {"cd", "set-location", "pushd"}:
            if len(argv) != 2 or any(target != "/dev/null" for _, target in redirects):
                return None
            target = argv[1]
            # Git Bash spells a Windows drive as /d/path.
            if os.name == "nt" and re.match(r"^/[A-Za-z]/", target):
                target = target[1] + ":" + target[2:]
            # The shell can track a logical cwd, so don't resolve links or parent traversal.
            new_cwd = _scope(target, cwd, (checkout,))
            if new_cwd is None or not new_cwd.is_dir() or (shell and redirects):
                return None
            # If a change can fail, later commands must only run after it succeeds.
            # A pipe executes cd in a subshell and cannot change the caller's cwd.
            if (index and split.segments[index - 1].operator == "|") or segment.operator == "|":
                return None
            if new_cwd != cwd and (
                any(part.operator == "||" for part in split.segments[:index])
                or any(part.operator != "&&" for part in split.segments[index:-1])
            ):
                return None
            cwd = new_cwd
            continue
        result.append(replace(request, cwd=str(cwd), arguments={**request.arguments, "command": segment_command},
                              raw={**request.raw, "command": segment_command}))
    return result or None


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _scope(value: str, cwd: Path, roots: tuple[Path, ...], *, follow_inside: bool = False) -> Path | None:
    """Check the literal path and each ancestor before following filesystem aliases."""
    if not value or any(c in value for c in "\x00*?[]{}~") or ("\\" in value and os.name != "nt"):
        return None
    path = Path(value)
    if path.anchor and (not path.is_absolute() or path.anchor.startswith(("//", "\\\\"))):
        return None
    parts = path.parts[1:] if path.anchor else path.parts
    if any((p == ".." and not follow_inside) or ":" in p
           or (p != ".." and (p.endswith((".", " ")) or _DEVICE.fullmatch(p))) for p in parts):
        return None
    target = cwd / path
    if not any(target.is_relative_to(root) for root in roots):
        return None
    if follow_inside:
        root = next(root for root in roots if target.is_relative_to(root))
        current = root
        try:
            for part in target.relative_to(root).parts:
                current = (current.parent if part == ".." else current / part).resolve()
                if not current.is_relative_to(root):
                    return None
        except (OSError, RuntimeError):
            return None
        target = current
    if os.name == "nt" and any(
        target.is_relative_to(Path(root))
        for root in (os.environ.get("PROGRAMDATA", "C:/ProgramData"), os.environ.get("SYSTEMROOT", "C:/Windows"))
        if root and Path(root).is_absolute()
    ):
        return None
    try:
        if not follow_inside:
            for ancestor in (*reversed(target.parents), target):
                try:
                    info = ancestor.lstat()
                except FileNotFoundError:
                    continue
                if _linked(info):
                    return None
        if target.resolve() != target:
            return None
    except (OSError, RuntimeError):
        return None
    return target


def _entries(root: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """Enumerate without following junctions, symlinks or mounted filesystems."""
    device = root.stat().st_dev
    with os.scandir(root) as entries:
        for entry in entries:
            path = Path(entry.path)
            info = entry.stat(follow_symlinks=False)
            yield path, info
            if _same_device(info, device) and not _linked(info) and stat.S_ISDIR(info.st_mode) and path.name != ".git":
                yield from _entries(path)


def _same_device(info: os.stat_result, device: int) -> bool:
    # Windows DirEntry.stat leaves st_dev unset. Its mounts are reparse points.
    return os.name == "nt" or info.st_dev == device


def _git_metadata(cwd: Path, *, checkout: Path | None = None) -> tuple[Path, Path] | None:
    """Pin Git reads and writes to this checkout and its linked metadata."""
    checkout = cwd if checkout is None else checkout
    if any(os.environ.get(key) for key in (
        "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    )):
        return None
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
            cwd=cwd, capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    lines = result.stdout.splitlines()
    if result.returncode or len(lines) != 3 or Path(lines[0]) != checkout:
        return None
    worktree_dir, common_dir = map(Path, lines[1:])
    if not worktree_dir.is_relative_to(common_dir):
        return None
    metadata = (
        checkout / ".git", worktree_dir / "HEAD", worktree_dir / "index",
        common_dir / "config", common_dir / "objects", common_dir / "refs",
    )
    if any(_scope(str(path), checkout, (path.parent,)) is None for path in metadata):
        return None
    return worktree_dir, common_dir


def _git_execution_is_local(cwd: Path, common_dir: Path, *, writes: bool, merge: bool = False) -> bool:
    config = f"{_GIT_EXEC_CONFIG}|{_GIT_MERGE_CONFIG}" if merge else _GIT_EXEC_CONFIG
    if writes:
        config += r"|^hook\..+\.command$"
    try:
        settings = subprocess.run(
            ["git", "config", "--show-scope", "--get-regexp", config],
            cwd=cwd, capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return False
    if settings.returncode not in (0, 1):
        return False
    for line in settings.stdout.splitlines():
        scope, _, entry = line.partition("\t")
        key, _, value = entry.partition(" ")
        if scope in {"system", "global"} and (
            _GIT_LFS_DEFAULTS.get(key) == value
            or (os.name == "nt" and key == "diff.astextplain.textconv" and value == "astextplain")
        ):
            continue
        if key in {
            "core.fsmonitor", "commit.gpgsign", "maintenance.prefetch.enabled",
            "merge.autostash", "merge.renormalize", "merge.verifysignatures", "submodule.recurse",
        } and value.lower() in {"false", "no", "off", "0"}:
            continue
        return False
    hooks = _GIT_HOOKS | _GIT_MERGE_HOOKS if merge else _GIT_HOOKS
    return not writes or all(
        not os.path.lexists(common_dir / "hooks" / hook) for hook in hooks
    )


def _git_value(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=5, check=False,
    )
    return "" if result.returncode else result.stdout.strip()


def _git_index_paths(cwd: Path) -> list[str] | None:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], cwd=cwd, capture_output=True, timeout=5, check=False,
    )
    return None if result.returncode else os.fsdecode(result.stdout).split("\0")[:-1]


def _network(kind: str | None, argv: list[str]) -> Literal["on", "off"]:
    return "on" if kind in NETWORK_CLASSES or argv[0] == "gh" else "off"


def _push_updates_only(argv: list[str], cwd: Path, ref: str) -> bool:
    """Ask Git which remote refs this exact push would update (after refspec and push configuration)."""
    result = subprocess.run(
        ["git", "push", "--dry-run", "--porcelain", "--no-verify", *argv[2:]],
        cwd=cwd, capture_output=True, text=True, timeout=60, check=False,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"},
    )
    lines = result.stdout.splitlines()
    if result.returncode or lines[-1:] != ["Done"]:
        return False
    destinations = [line.removeprefix("To ") for line in lines if line.startswith("To ")]
    if destinations != [_git_value(cwd, "remote", "get-url", "origin")]:
        return False
    updates = [line.split("\t") for line in lines[:-1] if not line.startswith("To ")]
    # Accept new, fast-forward and up-to-date refs only. Forced updates,
    # deletions and rejections are left to the owner.
    return bool(updates) and all(
        len(update) == 3 and update[0] in {" ", "*", "="} and update[1].rpartition(":")[2] == ref
        for update in updates
    )


def _gh_default_repo(cwd: Path) -> str | None:
    """Return the repository gh resolves in this checkout without GH_REPO or --repo."""
    gh = shutil.which("gh")
    if gh is None:
        return None
    result = subprocess.run(
        [gh, "repo", "set-default", "--view"], cwd=cwd, capture_output=True, text=True, timeout=15, check=False,
        env={**os.environ, "GH_PROMPT_DISABLED": "1", "NO_COLOR": "1"},
    )
    if result.returncode:
        return None
    if repo := result.stdout.strip():
        return repo.casefold()
    # Without a configured default gh picks among the remotes; only a lone origin is unambiguous.
    remote = _GITHUB_REMOTE.fullmatch(_git_value(cwd, "remote", "get-url", "origin"))
    if remote is None or _git_value(cwd, "remote").split() != ["origin"]:
        return None
    return remote[1].removesuffix(".git").casefold()


_GITHUB_REMOTE = re.compile(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+)")
_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:==[A-Za-z0-9][A-Za-z0-9_.+-]*)?")


@dataclass(frozen=True)
class Workspace:
    cwd: Path
    temp: Path | None
    initial: frozenset[Path]
    git_metadata: tuple[Path, Path] | None
    branch: str | None = None
    default_branch: str | None = None

    @classmethod
    def capture(cls, cwd: Path, temp: Path | None, *, autonomy: bool = False) -> Workspace:
        metadata = _git_metadata(cwd)
        branch = None
        default = None
        if metadata is not None and autonomy:
            branch = short_branch(_git_value(cwd, "symbolic-ref", "--quiet", "HEAD"))
            default = cls._default_branch(cwd)
        return cls(cwd, temp, frozenset(path for path, _ in _entries(cwd)), metadata, branch, default)

    @staticmethod
    def _default_branch(cwd: Path) -> str | None:
        ref = _git_value(cwd, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if ref.startswith("refs/remotes/origin/"):
            return short_branch("refs/heads/" + ref.removeprefix("refs/remotes/origin/"))
        return None

    @property
    def roots(self) -> tuple[Path, ...]:
        return (self.cwd,) if self.temp is None else (self.cwd, self.temp)

    def _write(self, raw: str, cwd: Path, *, follow_inside: bool = False) -> Path | None:
        target = _scope(raw, cwd, self.roots, follow_inside=follow_inside)
        if target is None or target in self.roots:
            return None
        root = next(root for root in self.roots if target.is_relative_to(root))
        if protected_write_path(target.relative_to(root).as_posix(), ()):
            return None
        if target.exists() and target.stat().st_nlink > 1 and not target.is_dir():
            return None
        return target

    def _cleanup(self, raw: str, cwd: Path, *, include_initial: bool = False) -> Path | None:
        target = self._write(raw, cwd)
        if target is None or (target in self.initial and not include_initial):
            return None
        if target.is_dir():
            if os.path.ismount(target):
                return None
            device = target.stat().st_dev
            if any(
                (child in self.initial and not include_initial)
                or _linked(info) or not _same_device(info, device) or self._write(str(child), cwd) is None
                for child, info in _entries(target)
            ):
                return None
        return target

    def _git(self, argv: list[str], cwd: Path) -> tuple[Path, ...] | None:
        if argv[1:2] == ["-C"]:
            if len(argv) < 4 or _scope(argv[2], cwd, (self.cwd,)) != self.cwd:
                return None
            del argv[1:3]
            cwd = self.cwd
        if len(argv) < 2:
            return None
        # Status can inspect the checkout from a subdirectory. Keep other commands at its root.
        subcommand, args = argv[1], argv[2:]
        if cwd != self.cwd and subcommand != "status":
            return None
        if self.git_metadata is None or _git_metadata(cwd, checkout=self.cwd) != self.git_metadata:
            return None
        if not _git_execution_is_local(
            cwd, self.git_metadata[1], writes=subcommand in {"add", "commit", "merge", "rm", "restore", "checkout"},
            merge=subcommand == "merge",
        ):
            return None
        if subcommand == "add":
            if not is_simple_git_add(_quoted(argv)) or not args:
                return None
            files = args[1:] if args[:1] == ["--"] else args
            if not files or any(path.startswith("-") for path in files):
                return None
            paths = [self._write(path, cwd) for path in files]
            if any(
                path is None or not path.is_relative_to(cwd) or path.is_dir() or any(
                    _readonly.sensitive_name(part)
                    or any(fnmatchcase(part.casefold(), pattern) for pattern in _SENSITIVE_ADD_NAMES)
                    for part in path.relative_to(cwd).parts
                )
                for path in paths
            ):
                return None
            return tuple(path for path in paths if path is not None)
        if subcommand in {"rm", "restore", "checkout"}:
            return self._git_checkout_local(subcommand, args, cwd)
        if subcommand == "commit":
            if (len(args) == 2 and args[0] == "-m") or (len(args) == 1 and args[0].startswith("--message=")):
                return (cwd,)
            if len(args) == 2 and args[0] == "-F":
                message = args[1]
            elif len(args) == 1 and args[0].startswith("--file="):
                message = args[0].removeprefix("--file=")
            else:
                return None
            path = self._write(message, cwd)
            return (path,) if path is not None and path.is_file() and not message.startswith("-") else None
        if subcommand == "merge":
            return self._git_merge(args, cwd)
        if tuple(argv[1:]) in _GIT_METADATA:
            return (cwd,)
        if subcommand == "rev-parse" and args[:1] == ["--git-path"]:
            return (cwd,) if len(args) == 2 and _readonly.operand_ok(args[1], git=False) else None
        return self._read(argv, cwd)

    def _git_checkout_local(self, subcommand: str, args: list[str], cwd: Path) -> tuple[Path, ...] | None:
        """Return paths for index/worktree-only Git operations."""
        source = None
        staged = False
        if subcommand == "rm":
            index = 0
            cached = False
            while index < len(args) and args[index].startswith("-") and args[index] != "--":
                option = args[index]
                if option == "--cached":
                    cached = True
                elif option not in {"-r", "--recursive", "-f", "--force", "--ignore-unmatch", "-q", "--quiet"}:
                    return None
                index += 1
            if not cached:
                return None
        elif subcommand == "restore":
            index = 0
            while index < len(args) and args[index] != "--":
                option = args[index]
                if option in {"--staged", "-S"}:
                    staged = True
                    index += 1
                elif option in {"--worktree", "-W", "--ignore-unmerged", "--overlay", "--no-overlay"}:
                    index += 1
                elif option == "--source" and index + 1 < len(args):
                    source = args[index + 1]
                    index += 2
                elif option.startswith("--source="):
                    source = option.removeprefix("--source=")
                    index += 1
                else:
                    break
        else:
            if args[:1] != ["--"]:
                return None
            index = 0
        if args[index:index + 1] == ["--"]:
            index += 1
        operands = args[index:]
        if not operands or any(path.startswith("-") for path in operands):
            return None
        paths = []
        for operand in operands:
            path = cwd if subcommand == "rm" and operand == "." else self._write(operand, cwd)
            if path is None:
                return None
            if subcommand != "rm" and (
                not path.is_relative_to(self.cwd) or not path.is_file() or operand.endswith(("/", "/."))
                or production_path(path.relative_to(self.cwd).as_posix())
            ):
                return None
            paths.append(path)
        if subcommand != "rm":
            # Git may match a directory in the index or source tree even when the
            # same name is a regular file on disk.
            names = [path.relative_to(self.cwd).as_posix() for path in paths]
            prefixes = tuple(name.casefold() + "/" for name in names)
            indexed = _git_index_paths(cwd)
            if indexed is None or any(path.casefold().startswith(prefixes) for path in indexed):
                return None
            if source is None and staged:
                source = "HEAD"
            if source is not None:
                if not source or source.startswith("-"):
                    return None
                trees = subprocess.run(
                    ["git", "ls-tree", "-d", "--name-only", "-z", source, "--", *names],
                    cwd=cwd, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}, capture_output=True, timeout=5, check=False,
                )
                if trees.returncode or trees.stdout:
                    return None
        return tuple(paths)

    def _git_merge(self, args: list[str], cwd: Path) -> tuple[Path, ...] | None:
        # Accept one unambiguous local origin tracking ref and no merge options.
        if len(args) != 1 or not re.fullmatch(r"origin/[A-Za-z0-9_/-][A-Za-z0-9_./-]*", args[0]):
            return None
        if (
            self.branch in {None, "main", "master", self.default_branch}
            or short_branch(_git_value(cwd, "symbolic-ref", "--quiet", "HEAD")) != self.branch
        ):
            return None
        if os.environ.get("GIT_EDITOR", "") not in {"", ":", "true"} or os.environ.get(
            "GIT_MERGE_AUTOEDIT", "",
        ).lower() not in {"", "false", "no", "off", "0"}:
            return None
        revision = _git_value(cwd, "rev-parse", "--verify", f"refs/remotes/{args[0]}^{{commit}}")
        if not revision or revision != _git_value(cwd, "rev-parse", "--verify", f"{args[0]}^{{commit}}"):
            return None
        changed = subprocess.run(
            ["git", "diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", "HEAD", revision],
            cwd=cwd, capture_output=True, timeout=5, check=False,
        )
        if changed.returncode or any(
            production_path(path) or self._write(path, cwd) is None
            for path in changed.stdout.decode("utf-8").split("\0") if path
        ):
            return None
        return (cwd,)

    def _read(self, argv: list[str], cwd: Path) -> tuple[Path, ...] | None:
        if argv[0] == "head" and (
            (len(argv) == 2 and re.fullmatch(r"-[0-9]+", argv[1]))
            or (len(argv) == 3 and argv[1] == "-n" and argv[2].isdigit())
        ):
            # A pipeline-only head reads stdin; the numeric limit is not a path.
            return (cwd,)
        if argv[0] == "gh" or ("-R" in argv[1:] and argv[0] == "grep") or (
            os.name == "nt" and argv[0] != "git" and any("," in arg for arg in argv[1:])
        ):
            return None
        rule = next((rule for rule in _readonly.packaged_policy() if rule.matches(argv)), None)
        if rule is None:
            return None
        # The read parser checks option/path syntax. Check literal operands
        # against live link boundaries as well (Git operands may be revisions).
        paths_only = False
        for word in argv[len(rule.command):]:
            if word == "--" and not paths_only:
                paths_only = True
            elif (paths_only or not word.startswith("-")) and ":" not in word and _scope(word, cwd, self.roots) is None:
                return None
        return (cwd,)

    def _redirect_targets(
        self, redirects: list[tuple[str, str]], cwd: Path, *, powershell: bool,
    ) -> tuple[Path | None, ...]:
        return tuple(
            self._write(target, cwd) for _, target in redirects if powershell or target != "/dev/null"
        )

    def _python(self, argv: list[str], cwd: Path) -> tuple[Path, ...] | None:
        binary = argv[0]
        if binary not in {"python", "python3", "python.exe", Path(sys.executable).as_posix()}:
            executable = _scope(binary, cwd, self.roots)
            if executable is None or executable.name not in {"python", "python3", "python.exe"}:
                return None
            if not (executable.parent.parent / "pyvenv.cfg").is_file():
                return None
        if argv[1:] == ["--version"]:
            # Approval cards describe the validated interpreter generically.
            # Normalize only after checking that an explicit path belongs to a
            # virtual environment within this workspace.
            argv[0] = "python"
            return (cwd,)
        if len(argv) == 3 and argv[1] == "-c" and (read := _PYTHON_LOCAL_READ.fullmatch(argv[2])):
            raw = read[1] or read[2]
            path = _scope(raw, cwd, (self.cwd,))
            if path is None or not path.is_file() or any(_readonly.sensitive_name(part) for part in path.parts):
                return None
            return (path,)
        start = 2 if argv[1:2] == ["-B"] else 1
        if len(argv) <= start + 1 or argv[start] != "-m":
            return None
        module, *args = argv[start + 1:]
        argv[:] = ["python", "-m", module, *args]
        if module == "venv":
            while args and args[0] in {"--copies", "--without-pip"}:
                args = args[1:]
            if len(args) != 1:
                return None
            dest = self._write(args[0], cwd)
            return (dest,) if dest is not None and not dest.exists() else None
        if module == "pytest":
            return self._pytest(args, cwd)
        if module == "unittest":
            if args[:1] != ["discover"]:
                return None
            args = args[1:]
            paths = []
            index = 0
            while index < len(args):
                if args[index] not in {"-s", "--start-directory", "-t", "--top-level-directory", "-p", "--pattern"}:
                    return None
                if index + 1 >= len(args):
                    return None
                value = args[index + 1]
                if args[index] not in {"-p", "--pattern"}:
                    path = _scope(value, cwd, (self.cwd,))
                    if path is None:
                        return None
                    paths.append(path)
                index += 2
            return tuple(paths or [cwd])
        if module == "compileall":
            while args and args[0] in {"-q", "-f"}:
                args = args[1:]
            if not args or any(arg.startswith("-") for arg in args):
                return None
            compile_paths = tuple(_scope(arg, cwd, (self.cwd,)) for arg in args)
            return tuple(path for path in compile_paths if path is not None) if compile_paths and all(compile_paths) else None
        if module == "ruff" and args[:1] == ["check"]:
            args = args[1:]
        elif module != "mypy":
            return None
        if _scope(f".{module}_cache", cwd, self.roots) is None:
            return None
        return (cwd,) if all(
            not arg.startswith(("-", "@")) and _scope(arg, cwd, (self.cwd,)) is not None for arg in args
        ) else None

    def _pytest(self, args: list[str], cwd: Path) -> tuple[Path, ...] | None:
        if _scope(".pytest_cache", cwd, self.roots) is None:
            return None
        dest = None
        index = 0
        while index < len(args):
            arg = args[index]
            index += 1
            if arg in {"-q", "-x", "-v", "-vv", "--no-header", "-s"} or re.fullmatch(
                r"-r[A-Za-z]+|--tb=[A-Za-z]+|--maxfail=[0-9]+", arg,
            ):
                continue
            if arg in {"-k", "-m", "-p", "--basetemp"}:
                if index == len(args) or args[index].startswith(("-", "@")):
                    return None
                value = args[index]
                index += 1
                if arg == "-p" and value != "no:cacheprovider":
                    return None
                if arg == "--basetemp" and (dest is not None or (dest := self._cleanup(value, cwd)) is None):
                    return None
                continue
            if arg.startswith(("-", "@")) or _scope(arg.split("::", 1)[0], cwd, (self.cwd,)) is None:
                return None
        return (dest or cwd,)

    def classify(self, request: ApprovalRequest) -> str:
        """Classify a single request. The registry handles compound requests."""
        paths = [request.cwd]
        if request.kind == "tool" and request.name in _EDIT_TOOLS:
            paths.extend(request.arguments.get(key) for key in _EDIT_PATH_KEYS)
        if any(isinstance(path, str) and production_path(path) for path in paths):
            return "production_task"
        if request.kind == "tool" and request.name in _EDIT_TOOLS:
            # Classify what the write really reaches: an in-checkout link to a production folder is a
            # production write, exactly like naming that folder directly.
            targets = self._edit_targets(request) or ()
            if any(target is not None and production_path(str(target)) for target in targets):
                return "production_task"
            return "edit_in_checkout" if self.action(request, ticket_kind="edit_in_checkout") else "unknown"
        command = request.arguments.get("command")
        if isinstance(command, str):
            parsed = _args(
                command, powershell=request.provider == "codex", normalize_windows_paths=True, allow_redirects=True,
            )
            if parsed is None:
                return "unknown"
            argv, redirects, shell = parsed
            if shell and redirects:
                cwd = _scope(request.cwd or str(self.cwd), self.cwd, (self.cwd,))
                if cwd is None or any(_scope(target, cwd, (self.cwd,)) is None for _, target in redirects):
                    return "unknown"
            kind = _ticket_class(argv, redirects, self.branch, self.default_branch)
            if kind == "delete_files" and self._temp_cleanup(request, command):
                return "checks_in_checkout"
            local = kind in {"delete_files", "checkout_local", "unknown"} and self._checkout_local(request, command)
            if local:
                return "checkout_local"
            if kind == "checkout_local":
                return "unknown"
            return kind
        return "unknown"

    def _checkout_local(self, request: ApprovalRequest, command: str) -> bool:
        """Whether a destructive operation is confined to checkout data."""
        parsed = _args(command, powershell=request.provider == "codex")
        cwd = _scope(request.cwd or str(self.cwd), self.cwd, (self.cwd,))
        if parsed is None or cwd is None:
            return False
        argv, _, _ = parsed
        try:
            paths = self._shell(argv.copy(), cwd, autonomy=True)
        except (OSError, subprocess.SubprocessError, UnicodeError, RecursionError):
            return False
        if not paths or any(path is None or not path.is_relative_to(self.cwd) for path in paths):
            return False
        binary = argv[0].casefold()
        if binary == "git":
            return argv[1:2] in (["restore"], ["checkout"]) or (
                argv[1:2] == ["rm"] and "--cached" in argv[2:]
            )
        if binary not in {"rm", "remove-item"} or self.git_metadata is None:
            return False
        try:
            if _git_metadata(self.cwd) != self.git_metadata or (indexed := _git_index_paths(self.cwd)) is None:
                return False
        except (OSError, subprocess.SubprocessError, UnicodeError):
            return False
        # Treat case aliases as tracked on any filesystem, including case-sensitive ones.
        names = {path.relative_to(self.cwd).as_posix().casefold() for path in paths if path is not None}
        prefixes = tuple(name + "/" for name in names)
        return not any(path.casefold() in names or path.casefold().startswith(prefixes) for path in indexed)

    def _temp_cleanup(self, request: ApprovalRequest, command: str) -> bool:
        """Whether an rm or Remove-Item only removes paths inside the job temp dir."""
        parsed = _args(command, powershell=request.provider == "codex")
        cwd = _scope(request.cwd or str(self.cwd), self.cwd, self.roots)
        if self.temp is None or parsed is None or cwd is None:
            return False
        argv, _, _ = parsed
        if argv[0].casefold() not in {"rm", "remove-item"}:
            return False
        try:
            paths = self._shell(argv, cwd, autonomy=True)
        except (OSError, RecursionError):
            return False
        temp = self.temp
        return bool(paths) and all(path is not None and path.is_relative_to(temp) for path in paths or ())

    def _edit_targets(self, request: ApprovalRequest, cwd: Path | None = None) -> tuple[Path | None, ...] | None:
        """Resolved targets of a file edit request (None for a target outside the roots)."""
        try:
            if cwd is None:
                cwd = _scope(request.cwd or str(self.cwd), self.cwd, self.roots)
            if cwd is None or not cwd.is_dir():
                return None
            return tuple(
                self._write(value, cwd, follow_inside=True) if isinstance(value, str) else None
                for key, value in request.arguments.items() if key in _EDIT_PATH_KEYS
            )
        except (OSError, RuntimeError, UnicodeError):
            return None

    def action(self, request: ApprovalRequest, *, ticket_kind: str | None = None) -> tuple[Path, CardAction] | None:
        try:
            return self._action(request, ticket_kind)
        except (OSError, subprocess.SubprocessError, UnicodeError, RecursionError):
            return None

    def _action(self, request: ApprovalRequest, kind: str | None) -> tuple[Path, CardAction] | None:
        cwd = _scope(request.cwd or str(self.cwd), self.cwd, self.roots)
        if cwd is None or not cwd.is_dir():
            return None
        if request.kind == "tool" and request.name in _EDIT_TOOLS:
            argv = ["bridge-edit", request.name]
            paths = self._edit_targets(request, cwd) or ()
        else:
            command = request.arguments.get("command")
            if (
                not isinstance(command, str)
                or (request.kind != "command" and request.name != "Bash")
                or (request.kind == "command" and request.raw.get("command") != command)
                or (request.kind == "command" and any(
                    request.raw.get(key) for key in ("additionalPermissions", "proposedNetworkPolicyAmendment")
                ))
            ):
                return None
            powershell = request.provider == "codex"
            parsed = _args(
                command, powershell=powershell,
                allow_redirects=kind in {"checks_in_checkout", "network_other"},
            )
            if parsed is None:
                return None
            argv, redirects, shell = parsed
            if shell == "cmd" and "/" not in argv[0]:
                # cmd searches the checkout for executables before PATH.
                suffixes = os.environ.get("PATHEXT", ".com;.exe;.bat;.cmd").split(";")
                if any(os.path.lexists(cwd / (argv[0] + suffix)) for suffix in ("", *suffixes)):
                    return None
            if argv[0] in {"gh", "gh.exe"} and not self._github_overrides_match_origin(argv, cwd):
                return None
            paths = self._shell(argv, cwd, autonomy=kind is not None) or ()
            if kind is not None and not paths:
                paths = self._autonomy_paths(kind, argv, cwd) or ()
            if paths and redirects:
                targets = self._redirect_targets(redirects, cwd, powershell=powershell)
                if shell and any(target is None or not target.is_relative_to(self.cwd) for target in targets):
                    return None
                # The command parser already validated all read operands. A
                # redirected check/network action affects only output files,
                # which may live in the separately card-scoped job temp root.
                paths = targets or paths
            if kind == "checks_in_checkout" and argv[0] in {"rm", "remove-item"} and not all(
                path is not None and self.temp is not None and path.is_relative_to(self.temp) for path in paths
            ):
                return None
        if not paths or any(path is None for path in paths):
            return None
        affected = tuple(path for path in paths if path is not None)
        # Checks may write only inside the job's directories and never to a production path.
        if kind == "checks_in_checkout" and any(
            production_path(path.relative_to(root).as_posix())
            for path in affected for root in self.roots if path.is_relative_to(root)
        ):
            return None
        for root in self.roots:
            if all(path.is_relative_to(root) for path in affected):
                # Temp cards cover effects inside the separately scoped job
                # temp directory. The native cwd and operands were checked above.
                return root, CardAction(
                    argv=tuple(argv), cwd=root, paths=affected,
                    branch=self.branch if kind == "git_push_job_branch" else None,
                    network=_network(kind, argv),
                )
        return None

    def network(self, request: ApprovalRequest, kind: str | None) -> Literal["on", "off"]:
        """Return the network state a card must carry for this request, without running anything."""
        command = request.arguments.get("command")
        parsed = _args(command, powershell=request.provider == "codex", allow_redirects=True) if isinstance(command, str) else None
        return _network(kind, parsed[0] if parsed else ["bridge-edit"])

    def _autonomy_paths(self, kind: str, argv: list[str], cwd: Path) -> tuple[Path, ...] | None:
        if kind in {"git_push_job_branch", "push_default_branch", "gh_pr_create", "gh_pr_merge", "network_other"}:
            if not self._network_action(kind, argv, cwd):
                return None
            if argv[0] == "curl" and (index := next(
                (i for i, arg in enumerate(argv) if arg in {"-o", "--output"}), None,
            )) is not None:
                output = self._write(argv[index + 1], cwd)
                return (output,) if output is not None else None
            return (cwd,)
        if (
            kind == "production_task" and os.name == "nt"
            and argv[0].lower() in {"schtasks", "schtasks.exe"} and len(argv) == 4
            and [value.lower() for value in argv[1:3]] == ["/run", "/tn"]
            and re.fullmatch(r"[\w /.-]+", argv[3]) and not argv[3].startswith(("/", "-"))
        ):
            argv[0] = "schtasks"
            return (cwd,)
        if kind == "package_install":
            return self._pip_install(argv, cwd)
        return None

    def _network_action(self, kind: str, argv: list[str], cwd: Path) -> bool:
        if kind == "network_other" and argv[0] == "curl":
            return _curl_get(argv)
        if kind == "network_other" and Path(argv[0]).name.casefold().removesuffix(".exe") in {"python", "python3"}:
            return _python_https_get(["python", *argv[1:]])
        if cwd != self.cwd or self.git_metadata is None or _git_metadata(cwd) != self.git_metadata:
            return False
        if argv[0] == "git" and argv[1:2] == ["push"]:
            current_default = self._default_branch(cwd)
            if current_default is None or current_default != self.default_branch or self.branch is None:
                return False
            if not self._clean_push_origin(cwd):
                return False
            words = _tokenize(_quoted(argv))
            if kind == "git_push_job_branch":
                if words is None or not push_grantable(words, self.branch):
                    return False
                target = self.branch
            elif argv[3] != current_default or short_branch(
                _git_value(cwd, "symbolic-ref", "--quiet", "HEAD"),
            ) != current_default:
                return False
            else:
                target = current_default
            return _push_updates_only(argv, cwd, "refs/heads/" + target)
        if argv[:3] == ["git", "ls-remote", "origin"]:
            return len(argv) == 3 and _GITHUB_REMOTE.fullmatch(_git_value(cwd, "remote", "get-url", "origin")) is not None
        if argv[0] != "gh" or not _GITHUB_REMOTE.fullmatch(_git_value(cwd, "remote", "get-url", "origin")):
            return False
        if kind == "gh_pr_merge":
            args = argv[3:]
            if args and re.fullmatch(r"[1-9][0-9]*", args[0]):
                args = args[1:]
            return argv[1:3] == ["pr", "merge"] and (not args or args in [["--merge"], ["--squash"], ["--rebase"]])
        if kind == "gh_pr_create" and self.branch and self.branch not in {"main", "master", self.default_branch}:
            words = _tokenize(_quoted(argv))
            return (
                words is not None and pr_create_grantable(words, self.branch, require_head=True)
                and short_branch(_git_value(cwd, "symbolic-ref", "--quiet", "HEAD")) == self.branch
            )
        return False

    def _github_overrides_match_origin(self, argv: list[str], cwd: Path) -> bool:
        host = os.environ.get("GH_HOST", "").lower()
        if host and host != "github.com":
            return False
        overrides = [repo] if (repo := os.environ.get("GH_REPO")) else []
        args = iter(argv[1:])
        for arg in args:
            if arg == "--":
                break
            flag, sep, value = arg.partition("=")
            if flag in {"--repo", "-R"}:
                overrides.append(value if sep else next(args, ""))
        if cwd != self.cwd or self.git_metadata is None or _git_metadata(cwd) != self.git_metadata:
            return False
        remote = _GITHUB_REMOTE.fullmatch(_git_value(cwd, "remote", "get-url", "origin"))
        if remote is None:
            return False
        origin = remote[1].removesuffix(".git").casefold()
        if not overrides:
            return _gh_default_repo(cwd) in {origin, f"github.com/{origin}"}
        # A hostless repo override uses gh's configured default host when GH_HOST is unset.
        allowed = {f"github.com/{origin}"}
        if host:
            allowed.add(origin)
        return all(override.casefold() in allowed for override in overrides)

    def _clean_push_origin(self, cwd: Path) -> bool:
        assert self.git_metadata is not None
        remote = _git_value(cwd, "remote", "get-url", "--push", "--all", "origin")
        return (
            _GITHUB_REMOTE.fullmatch(remote) is not None
            and remote == _git_value(cwd, "remote", "get-url", "origin")
            and _git_execution_is_local(cwd, self.git_metadata[1], writes=True)
            and not os.path.lexists(self.git_metadata[1] / "hooks" / "pre-push")
            and not any(_git_value(cwd, "config", "--get", key) for key in (
                "core.sshCommand", "remote.origin.mirror", "push.followTags", "push.recurseSubmodules",
            ))
        )

    def _pip_install(self, argv: list[str], cwd: Path) -> tuple[Path, ...] | None:
        if argv[:4] != ["python", "-I", "-m", "pip"]:
            return None
        args = argv[4:]
        if args[:5] != ["install", "--isolated", "--no-cache-dir", "--only-binary=:all:", "--target"] or len(args) < 7:
            return None
        target = self._write(args[5], cwd)
        if target is not None and not target.exists() and all(_PACKAGE.fullmatch(name) for name in args[6:]):
            return (target,)
        return None

    def _shell(self, argv: list[str], cwd: Path, *, autonomy: bool = False) -> tuple[Path | None, ...] | None:
        executable = argv[0]
        if executable == "git":
            return self._git(argv, cwd)
        if executable in {"gh", "gh.exe"}:
            argv[0] = "gh"
            if any(rule.command in _GH_READS and rule.matches(argv) for rule in _readonly.packaged_policy()):
                return (cwd,)
            return None
        if Path(executable).name in {"python", "python3", "python.exe"}:
            return self._python(argv, cwd)
        if executable == "rm":
            args = argv[1:]
            while args and re.fullmatch(r"-[rfRd]+", args[0]):
                args = args[1:]
            if args[:1] == ["--"]:
                args = args[1:]
            if any(arg.startswith("-") or (os.name == "nt" and "," in arg) for arg in args):
                return None
            return tuple(self._cleanup(arg, cwd, include_initial=autonomy) for arg in args)
        if executable.casefold() == "remove-item":
            argv[0] = "remove-item"
            args = argv[1:]
            path = None
            flags = []
            if len(args) >= 2 and args[0].casefold() in {"-literalpath", "-path"}:
                path, flags = args[1], args[2:]
            elif args:
                path, flags = args[0], args[1:]
            if path is not None and "," not in path and all(
                arg.casefold() in {"-force", "-recurse"} for arg in flags
            ):
                return (self._cleanup(path, cwd, include_initial=autonomy),)
            return None
        if executable == "mkdir" and len(argv) == 2 and not argv[1].startswith("-") and "," not in argv[1]:
            return (self._write(argv[1], cwd),)
        return self._read(argv, cwd)


def _quoted(argv: list[str]) -> str:
    return " ".join(f'"{arg}"' if " " in arg else arg for arg in argv)
