"""Wake one Plan once using the machine's native logins."""

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
from getpass import getuser
from pathlib import Path, PureWindowsPath
from time import time
from typing import Never
from urllib.parse import urlparse

from lazybridge import Store
from lazybridge.engines.plan import ConcurrentPlanRunError

from lazytools.code_bridge import _cloud
from lazytools.code_bridge._store import default_db_path

from .github_adapter import GITHUB_LOGIN, GitHub
from .local_writer import JOB_ID, LocalWriter
from .pipeline import WRITER_DEADLINE, Workflow, can_decide, decide_send, land_plan, produce_plan
from .reviewers import Reviewer, qualify_reviewer, resolve_codex
from .writer import TASK, CodexCloud, ConfigurationError, Stop, Transient, Writer

DONE, USAGE, WAITING, BLOCKED, BUSY, READY, NEEDS_DECISION = 0, 1, 2, 3, 5, 6, 7


def _binding_matches(saved, current) -> bool:
    """Permit pre-facade bindings that do not contain the newly optional routing keys."""
    optional = {"writer", "engine", "model", "effort", "tier", "strict"}
    return saved == current or (
        isinstance(saved, dict)
        and all(current.get(key) == value for key, value in saved.items())
        and set(current) - set(saved) <= optional
    )


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.print_usage(sys.stderr)
        self.exit(USAGE, f"{self.prog}: error: {message}\n")


def emit(status, **fields):
    print(json.dumps({"status": status, **fields}), flush=True)


def positive_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite positive number of seconds")
    return seconds


def arguments(argv=None):
    parser = ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    produce = modes.add_parser("produce")
    produce.add_argument("run")
    produce.add_argument("brief", type=Path)
    produce.add_argument("--title", required=True)
    land = modes.add_parser("land")
    land.add_argument("pr", type=int)
    land.add_argument("--reviewer", choices=("codex", "claude"), help="Defaults to the other writer engine")
    land.add_argument(
        "--gate", type=Path, default=os.getenv("LAZYTOOLS_PIPELINE_GATE"),
        help="Versioned safe_merge.sh (default: LAZYTOOLS_PIPELINE_GATE)",
    )
    land.add_argument(
        "--bash", default=os.getenv("LAZYTOOLS_PIPELINE_BASH"),
        help="Bash command or absolute path (default: LAZYTOOLS_PIPELINE_BASH or bash on PATH)",
    )
    decision = modes.add_parser("decide")
    decision.add_argument("run")
    choice = decision.add_mutually_exclusive_group(required=True)
    choice.add_argument("--sent", metavar="RECEIPT")
    choice.add_argument("--not-sent", action="store_true")
    for mode in (produce, land, decision):
        mode.add_argument(
            "--workspace", type=Path,
            default=os.getenv("LAZYTOOLS_PIPELINE_WORKSPACE") or Path.home() / ".lazytools" / "pipeline",
            help="Directory holding .runs (default: LAZYTOOLS_PIPELINE_WORKSPACE or ~/.lazytools/pipeline)",
        )
    for mode in (produce, land):
        mode.add_argument("--writer", choices=("local", "cloud"), default="cloud")
        mode.add_argument(
            "--repo-root", type=Path, default=os.getenv("LAZYTOOLS_PIPELINE_REPO_ROOT"),
            help="Local source checkout (default: LAZYTOOLS_PIPELINE_REPO_ROOT)",
        )
        mode.add_argument("--engine", choices=("codex", "claude"), default="codex", help="Local writer engine")
        mode.add_argument("--model")
        mode.add_argument("--effort")
        mode.add_argument("--tier")
        mode.add_argument("--strict", action="store_true")
        mode.add_argument(
            "--cloud-environment", default=os.getenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT"),
            help="Codex Cloud environment ID (default: environment variable or bridge repo map)",
        )
        mode.add_argument(
            "--writer-deadline", type=positive_seconds,
            default=os.getenv("LAZYTOOLS_PIPELINE_WRITER_DEADLINE", str(WRITER_DEADLINE)),
            help="Maximum pending time in seconds (default: LAZYTOOLS_PIPELINE_WRITER_DEADLINE or 10800)",
        )
    args = parser.parse_args(argv)
    if args.mode in {"produce", "decide"} and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.run):
        parser.error("run ID must use lowercase letters, digits and hyphens (1-63 characters)")
    if args.mode == "land" and args.pr < 1:
        parser.error("PR number must be positive")
    if args.mode == "decide" and args.sent is not None and not re.fullmatch(f"(?:{TASK}|{JOB_ID})", args.sent):
        parser.error("--sent requires a Codex Cloud task ID or a full code-bridge job ID")
    if args.mode == "land" and args.reviewer is None:
        args.reviewer = "codex" if args.writer == "local" and args.engine == "claude" else "claude"
    return args


def stored_logins():
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                 "GH_DEBUG", "OPENAI_API_KEY", "CODEX_API_KEY", "ANTHROPIC_API_KEY",
                 "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        os.environ.pop(name, None)
    os.environ.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
                      GH_NO_EXTENSION_UPDATE_NOTIFIER="1", NO_COLOR="1")


def preflight_github() -> None:
    if not shutil.which("git"):
        raise ConfigurationError("Git executable was not found on PATH. Install Git before resuming the pipeline.")
    gh = shutil.which("gh")
    if not gh:
        raise ConfigurationError("GitHub CLI (gh) was not found on PATH. Install it before resuming the pipeline.")
    try:
        result = subprocess.run([gh, "auth", "token", "--hostname", "github.com"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    except subprocess.TimeoutExpired:
        raise Transient("Timed out checking the stored GitHub CLI credential") from None
    except OSError:
        raise ConfigurationError("Cannot run GitHub CLI (gh) to check its stored credential") from None
    if result.returncode:
        raise ConfigurationError(GITHUB_LOGIN)


def resolve_bash(configured: str | None) -> str:
    executable = shutil.which(configured or "bash")
    if executable is None:
        raise ConfigurationError("Bash was not found. Set --bash or LAZYTOOLS_PIPELINE_BASH to its executable")
    resolved = Path(executable).resolve()
    if sys.platform == "win32":
        wsl_bash = PureWindowsPath(os.getenv("SYSTEMROOT", r"C:\Windows")) / "System32" / "bash.exe"
        refused = {wsl_bash, PureWindowsPath(r"C:\Windows\System32\bash.exe")}
        if refused.intersection((PureWindowsPath(executable), PureWindowsPath(resolved))):
            raise ConfigurationError("WSL bash.exe cannot run the merge gate. Set --bash or LAZYTOOLS_PIPELINE_BASH to Git Bash")
    return str(resolved)


def directory(workspace: Path, *parts: str) -> Path:
    path = workspace.joinpath(".runs", *parts)
    if path.resolve() != path:
        raise Stop("Run directory must stay inside this workspace")
    path.mkdir(parents=True, exist_ok=True)
    return path


def invoke(agent, store, task):
    if terminal := store.read("terminal"):
        emit("blocked", reason=terminal)
        return BLOCKED
    try:
        result = agent(json.dumps(task))
    except ConcurrentPlanRunError:
        emit("busy")
        return BUSY
    if result.ok:
        # A completed LazyBridge 1.11 Plan returns the seed on later wakes.
        emit(**store.read("outcome"))
        return DONE
    error = result.error
    if error.type == "PlanPaused":
        ready = re.search(r"Ready for lead merge; head=([a-f0-9]{40})$", error.message)
        if ready:
            emit("ready", pr=task["pr"], head=ready[1])
            return READY
        wake = re.search(r"wake_at=(\d+\.\d+)$", error.message)
        emit("waiting", reason=error.message, **({"wake_at": float(wake[1])} if wake else {}))
        return WAITING
    if error.type == "ConcurrentPlanRunError":
        emit("busy")
        return BUSY
    if error.type == "UnknownOutcome":
        emit("needs-decision", reason=error.message)
        return NEEDS_DECISION
    if error.type in {"ConfigurationError", "Transient"}:
        emit("blocked", reason=error.message)
        return BLOCKED
    emit("blocked", reason=store.read("terminal") or f"Plan failed ({error.type})")
    return BLOCKED


def decide(workspace: Path, run: str, receipt: str | None) -> int:
    root = workspace / ".runs"
    paths = [*root.glob(f"produce/*/*/{run}/state.sqlite"), *root.glob("land/*/*/[0-9]*/state.sqlite")]
    matches: list[tuple[Path, str]] = []
    for path in paths:
        if path.is_file() and path.resolve() == path:
            with Store(db=str(path)) as store:
                matches.extend((path, key) for key in store.keys()  # noqa: SIM118 (Store is not a dict)
                               if key.startswith(f"send:{run}:") and can_decide(store.read(key)))
    if len(matches) != 1:
        raise Stop(f"Expected one decidable unknown outcome for run {run}; found {len(matches)}")
    path, key = matches[0]
    with Store(db=str(path)) as store:
        emit("decided", key=key, **decide_send(store, key, receipt, getuser(), time()))
    return DONE


TEMP_KEYS = ("TEMP", "TMP", "TMPDIR")


def require_checkout(root: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=root, env=env, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ConfigurationError("Cannot run git to check --repo-root") from None
    if result.returncode:
        raise ConfigurationError(f"--repo-root {root} is not a usable git checkout")


def parse_github_origin(url: str) -> tuple[str, str]:
    """Return the owner and repository from a supported github.com origin URL."""
    value = url.strip()
    if value.startswith("git@github.com:"):
        path = value.removeprefix("git@github.com:")
    else:
        parsed = urlparse(value)
        if parsed.scheme not in {"https", "ssh"} or parsed.hostname != "github.com":
            raise ValueError("origin must be a github.com HTTPS or SSH URL")
        if parsed.scheme == "ssh" and parsed.username != "git":
            raise ValueError("origin must use the git user for github.com SSH")
        path = parsed.path.lstrip("/")
    path = path.removesuffix("/").removesuffix(".git")
    parts = path.split("/")
    owner = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
    repository = re.compile(r"[A-Za-z0-9_.-]+")
    if (len(parts) != 2 or len(parts[0]) > 39 or len(parts[1]) > 100
            or not owner.fullmatch(parts[0]) or not repository.fullmatch(parts[1])
            or parts[1] in {".", ".."} or parts[1].startswith("-")):
        raise ValueError("origin must identify one github.com owner/repository")
    return parts[0], parts[1]


def _repository_from_produce_run(workspace: Path, repository: str, pr: int) -> str | None:
    """Return the repository recorded by the produce run which created *pr*."""
    owner, name = repository.split("/", 1)
    root = workspace / ".runs" / "produce" / owner / name
    if not root.is_dir():
        return None
    matches = []
    for path in root.glob("*/state.sqlite"):
        if path.resolve() != path:
            continue
        with Store(db=str(path)) as store:
            outcome = store.read("outcome")
            repository = store.read("repository")
        if isinstance(outcome, dict) and outcome.get("pr") == pr and isinstance(repository, str):
            matches.append(repository)
    return matches[0] if len(set(matches)) == 1 else None


def recorded_repository(store: Store, requested: str) -> str:
    """Resolve a run's repository once and retain it in its durable Store."""
    repository = store.read("repository")
    if repository is not None:
        if not isinstance(repository, str) or not re.fullmatch(
            r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*/[A-Za-z0-9_.-]+", repository
        ):
            raise Stop("Run has an invalid recorded GitHub repository")
        if repository != requested:
            raise Stop(f"Run belongs to {repository}, not requested repository {requested}")
        return repository
    store.compare_and_swap("repository", None, requested)
    repository = store.read("repository")
    if repository != requested:
        raise Stop("Run repository changed while it was being recorded")
    return repository


def checkout_github_repository(root: Path) -> tuple[str, str]:
    """Resolve and validate the checkout's origin as a public GitHub repository name."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            text=True, capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise ConfigurationError("Cannot read the checkout's Git origin") from None
    if result.returncode or not result.stdout.strip():
        raise ConfigurationError("Pipeline delegation requires the checkout to have an origin remote")
    try:
        return parse_github_origin(result.stdout)
    except ValueError as error:
        raise ConfigurationError(f"Pipeline delegation requires a github.com origin: {error}") from None


def resolve_cloud_environment(configured: str | None, repo_root: Path | None) -> str:
    if configured:
        return configured
    if repo_root is None:
        raise ConfigurationError(
            "Set --repo-root or LAZYTOOLS_PIPELINE_REPO_ROOT to select an environment from the bridge repo map"
        )
    try:
        slug = _cloud.repo_slug(repo_root)
        return _cloud.provider("codex").env_for(slug, _cloud.load_config())
    except _cloud.CloudEnvUnmapped:
        raise ConfigurationError(
            "Set --cloud-environment, LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT, "
            "or map this repository in [cloud.codex.envs]"
        ) from None
    except (_cloud.CloudError, OSError, subprocess.TimeoutExpired, ValueError) as error:
        raise ConfigurationError(f"Cannot resolve the Codex Cloud environment: {error}") from None


def run(args: argparse.Namespace) -> int:
    workspace = args.workspace.resolve()
    if args.mode == "decide":
        return decide(workspace, args.run, args.sent)
    producing = args.mode == "produce"
    local = args.writer == "local"
    if args.repo_root is None:
        raise ConfigurationError(
            "Every pipeline writer requires --repo-root or LAZYTOOLS_PIPELINE_REPO_ROOT "
            "because repository identity comes from the checkout"
        )
    repo_root = args.repo_root.expanduser().resolve()
    if not repo_root.is_dir():
        raise ConfigurationError(f"--repo-root {repo_root} is not an existing directory")
    require_checkout(repo_root)
    owner, name = checkout_github_repository(repo_root)
    requested_repository = f"{owner}/{name}"
    # The local writer launches this exact interpreter module.
    if local and importlib.util.find_spec("lazytools.code_bridge") is None:
        raise ConfigurationError("lazytools.code_bridge is not importable. Install lazytools before using the local writer")
    if producing:
        gate = bash = None
        try:
            brief = args.brief.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            raise ConfigurationError("Supply a readable UTF-8 brief file") from None
        if not brief.strip() or len(brief.encode()) > 60_000:
            raise ConfigurationError("Supply a nonempty public brief of at most 60000 bytes")
        if not args.title.strip() or len(args.title) > 160 or "\n" in args.title or "\r" in args.title:
            raise ConfigurationError("Supply a single-line public PR title of at most 160 characters")
    else:
        if args.gate is None or not args.gate.is_file():
            raise ConfigurationError("Set --gate or LAZYTOOLS_PIPELINE_GATE to an existing versioned safe_merge.sh")
        gate = args.gate.resolve()
        bash = resolve_bash(args.bash)
    # The local writer needs Codex only when the reviewer is Codex.
    codex = resolve_codex() if not local or (not producing and args.reviewer == "codex") else ""
    if not producing:
        qualify_reviewer(args.reviewer, codex)
    stored_logins()
    preflight_github()
    if not local:
        # Resolve all cloud configuration before creating durable run state.
        args.cloud_environment = resolve_cloud_environment(args.cloud_environment, repo_root)
    launch_env = dict(os.environ)  # the bridge must not inherit the run directory as TEMP
    work = directory(workspace, args.mode, owner, name, args.run if producing else str(args.pr))
    for key in TEMP_KEYS:
        os.environ[key] = work.as_posix()
    engine = args.engine if local else "codex"
    store = Store(db=str(work / "state.sqlite"))
    try:
        repository = recorded_repository(store, requested_repository)
        if not local:
            environment = store.read("cloud_environment")
            if environment is None:
                environment = args.cloud_environment
                store.compare_and_swap("cloud_environment", None, environment)
                environment = store.read("cloud_environment")
            args.cloud_environment = environment
        github = GitHub(work, gate, repository, bash=bash, writer_engine=engine)
        if producing:
            binding = {
                "title": args.title,
                "brief_sha256": hashlib.sha256(brief.encode()).hexdigest(),
            }
            if args.writer != "cloud":
                binding["writer"] = args.writer
            if args.engine != "codex":
                binding["engine"] = engine
            task = {"run": args.run}
        else:
            binding = {"reviewer": args.reviewer, "gate": str(github.gate)}
            task = {"pr": args.pr}
        binding["revision"] = 1
        if local:
            bridge_db = default_db_path().resolve()
            binding.update(writer="local", engine=engine, repo_root=str(repo_root), bridge_db=str(bridge_db))
            routing = {"tier": args.tier, "strict": args.strict or None}
            if producing:  # the land binding never carries writer model/effort
                routing.update(model=args.model, effort=args.effort)
            binding.update({key: value for key, value in routing.items() if value is not None})
            writer: Writer = LocalWriter(repo_root, engine, github, store, bridge_db, model=args.model,
                                         effort=args.effort, tier=args.tier, strict=args.strict, env=launch_env)
        if not store.compare_and_swap("binding", None, binding) and not _binding_matches(store.read("binding"), binding):
            raise Stop("Run arguments differ from the binding saved on its first wake")
        if not local:
            writer = CodexCloud(codex, args.cloud_environment, repository, github, time)
        label = "Local bridge job" if local else "Cloud task"
        flow = Workflow(github, writer, store, writer_deadline=args.writer_deadline, writer_label=label)
        plan = (produce_plan(flow, args.run, args.title, brief) if producing else
                land_plan(flow, args.pr, Reviewer(
                    args.reviewer, work, github, time, tier=args.tier
                ), writer_engine=engine))
        return invoke(plan, store, task)
    finally:
        store.close()


def main(argv=None) -> int:
    try:
        return run(arguments(argv))
    except Transient as error:
        emit("waiting", reason=str(error))
        return WAITING
    except Stop as error:
        emit("blocked", reason=str(error))
    except Exception as error:
        emit("blocked", reason=f"Runner failed ({type(error).__name__})")
    return BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())
