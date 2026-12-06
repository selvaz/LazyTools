"""Writer contract and Codex Cloud transport."""

import re
import subprocess
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol


class Stop(RuntimeError):
    """A terminal condition that needs the lead."""


class ConfigurationError(Stop):
    """A local setup error that can be corrected before resuming the run."""


class Transient(RuntimeError):
    """An operation that can be retried from its checkpoint."""


class NotSent(Exception):
    """Submit failed strictly before anything could have been launched."""

    def __init__(self, cause):
        super().__init__(str(cause))
        self.cause = cause


class RateLimited(Exception):
    def __init__(self, delay=None):
        self.delay = delay


AUTH_FAILURE = re.compile(
    r"\b(?:(?:http|status(?: code)?|api error)[ :=]+401|401\s*[:(-]?\s*unauthorized|"
    r"unauthenticated|authentication(?:_error| (?:failed|required))|requires authentication|not (?:logged|signed) in|"
    r"bad credentials|invalid (?:credentials|api key|token)|gh auth login|(?:run|use) /login|"
    r"(?:oauth |access |refresh )?token (?:has |is )?(?:expired|revoked|invalid)|"
    r"(?:expired|revoked) (?:oauth |access |refresh )?token|log out and (?:log|sign) in again)\b",
    re.I,
)
CODEX_LOGIN = "Codex Cloud authentication failed. Refresh the stored login with `codex login`."


def authentication_failed(text: str) -> bool:
    return bool(AUTH_FAILURE.search(text))


def rate_limit(text, now):
    """Interpret quota hints without storing provider output."""
    if not re.search(r"\b429\b|rate.limit|quota|usage limit|hit your limit|retry-after:", text, re.I):
        return None
    header = re.search(r"^\s*Retry-After:\s*(.+)$", text, re.I | re.M)
    if header:
        value = header[1].strip()
        try:
            if value.isdecimal():
                return RateLimited(float(value))
            date = parsedate_to_datetime(value)
            return RateLimited(date.replace(tzinfo=date.tzinfo or UTC).timestamp() - now)
        except (ValueError, TypeError, OverflowError):
            pass
    reset = re.search(r"^x-ratelimit-reset:\s*(\d{10})\s*$", text, re.I | re.M)
    return RateLimited(int(reset[1]) - now if reset else None)


@dataclass(frozen=True)
class Base:
    source: str
    parent: str
    branch: str
    expected: str | None
    operation: str


@dataclass(frozen=True)
class Published:
    branch: str
    head: str


class Writer(Protocol):
    def submit(self, brief: str, base: Base) -> str:
        """Return the receipt. Raise Stop when the outcome is unknown."""

    def poll(self, receipt: str, base: Base) -> Published | None:
        """Return a remote result, None while pending, or raise Stop/Transient/RateLimited."""


def command(argv, *, cwd=None, data=b"", env=None, timeout=180):
    try:
        return subprocess.run(argv, cwd=cwd, input=data, capture_output=True, env=env, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Transient(f"{Path(argv[0]).name} transport: {type(error).__name__}") from None


TASK = r"task_[A-Za-z0-9_-]+"
URL = re.compile(r"https://chatgpt\.com/codex/(?:tasks?|t)/(" + TASK + r")(?=[/?#\s]|$)")


class CodexCloud:
    def __init__(self, executable, environment, repository, git, clock, shell=command):
        self.executable, self.environment = executable, environment
        self.repository = repository
        self.git, self.clock, self.shell = git, clock, shell

    def cli(self, *args, data=b""):
        return self.shell([self.executable, "cloud", *args], cwd=self.git.root, data=data)

    def submit(self, brief, base):
        prompt = (
            f"Work in {self.repository} on {base.source} at {base.parent}. "
            "Verify the initial HEAD before editing and stop if it differs. "
            "Leave the change as a patch against that HEAD. Publishing and tests are handled by "
            "the caller and GitHub CI. Use only public information. Do not touch CI or workflow "
            "files in .github/, .circleci/, .gitlab-ci*, azure-pipelines*, or Jenkinsfile.\n\n" + brief
        )
        result = self.cli("exec", "--env", self.environment, "--branch", base.source,
                          "-", data=prompt.encode())
        urls = set(URL.findall(result.stdout.decode(errors="replace")))
        if result.returncode or len(urls) != 1:
            if authentication_failed((result.stderr + b"\n" + result.stdout).decode(errors="replace")):
                raise ConfigurationError(CODEX_LOGIN)
            throttled = result.returncode and rate_limit(result.stderr.decode(errors="replace"), self.clock())
            hint = ", throttled" if throttled else ""
            raise Stop(f"Cloud submit outcome unknown (exit {result.returncode}, {len(urls)} receipt IDs{hint})")
        return urls.pop()

    def poll(self, receipt, base):
        if not re.fullmatch(TASK, receipt):
            raise Stop("Invalid Codex Cloud receipt")
        # A process can die after push but before the Store records its result.
        if head := self.git.published(base):
            return Published(base.branch, head)
        status = self.read("status", receipt)
        state = re.match(rb"\s*\[([A-Z_]+)\]", status.stdout)
        if state and state[1] in (b"PENDING", b"RUNNING"):
            return None
        if state and state[1] in (b"ERROR", b"FAILED", b"CANCELLED", b"CANCELED"):
            raise Stop(f"Cloud task {receipt} ended in {state[1].decode()}")
        if not state or state[1] not in (b"READY", b"APPLIED"):
            label = state[1].decode() if state and len(state[1]) <= 16 else "unparsed"
            raise Transient(f"Unrecognized Cloud status for {receipt} ({label}, exit {status.returncode})")
        result = self.read("diff", receipt)
        diff = re.search(rb"^diff --git ", result.stdout, re.M)
        if result.returncode and not re.search(rb"no (?:changes|diff)|empty (?:patch|diff)",
                                               result.stdout + result.stderr, re.I):
            raise Transient(f"Cloud diff unavailable for {receipt} (exit {result.returncode})")
        if not diff:
            raise Stop(f"Cloud task {receipt} returned an empty patch")
        return Published(base.branch, self.git.publish(base, result.stdout[diff.start():]))

    def read(self, action, receipt):
        result = self.cli(action, receipt)
        is_state = action == "status" and re.match(rb"\s*\[[A-Z_]+\]", result.stdout)
        is_patch = action == "diff" and re.search(rb"^diff --git ", result.stdout, re.M)
        if result.returncode or not (is_state or is_patch):
            output = result.stderr if is_state or is_patch else result.stdout + b"\n" + result.stderr
            text = output.decode(errors="replace")
            if authentication_failed(text):
                raise ConfigurationError(CODEX_LOGIN)
            if limited := rate_limit(text, self.clock()):
                raise limited
        return result
