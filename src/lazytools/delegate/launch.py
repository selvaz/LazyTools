"""Launch seams that reuse the bridge router and detached-process helper."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from lazytools.code_bridge import _cloud, _cloud_place
from lazytools.code_bridge._credentials import job_environment
from lazytools.code_bridge.cli import _spawn_detached
from lazytools.pipeline.run import resolve_cloud_environment
from lazytools.pipeline.writer import ConfigurationError

from .pipeline_handle import workspace


def launch(**options: Any) -> str:
    options = dict(options)
    options["where"] = _placement(options)
    if options["mode"] == "strict" and options["where"] == "cloud":
        raise ValueError("mode='strict' cannot be used with cloud placement")
    return _pipeline(options) if options["approach"] == "pipeline" else _job(options)


def _placement(options: dict[str, Any]) -> str:
    requested = options["where"]
    if options["profile"] in ("read-only", "review"):
        if requested == "cloud":
            raise ValueError(f"profile={options['profile']!r} cannot be used with cloud placement")
        if requested == "auto":
            return "local"
    if requested != "auto":
        return requested
    config = _cloud.load_config()
    cwd = options["repo"] if options.get("engine") == "codex" else None
    return _cloud_place.decide_for_repo(requested, config=config, engine=options.get("engine"), cwd=cwd).where


def _job(o: dict[str, Any]) -> str:
    if o["where"] == "cloud":
        if not o.get("engine"):
            raise ValueError("cloud job delegation requires an explicit engine")
        selected = [key for key in ("model", "effort", "tier") if o.get(key)]
        if selected:
            raise ValueError(f"cloud job delegation cannot honour {', '.join(selected)}")
    cmd = [
        sys.executable,
        "-m",
        "lazytools.code_bridge",
        "run",
        "--detach",
        "--json",
        "--cwd",
        o["repo"],
        "--task",
        o["task"],
        "--where",
        o["where"],
    ]
    if o["where"] == "local":
        profile = {"read-only": "review", "review": "review", "edit-and-run": "default"}[o["profile"]]
        cmd += ["--profile", profile]
    for key in ("engine", "model", "effort", "tier"):
        if o.get(key):
            cmd += [f"--{key}", str(o[key])]
    if not o.get("engine") and not o.get("tier"):
        cmd += ["--tier", "basic"]
    if o["mode"] == "strict":
        cmd += ["--strict"]
    if o["where"] == "cloud":
        cmd += ["--allow-cloud"]
    result = subprocess.run(
        cmd, text=True, capture_output=True, stdin=subprocess.DEVNULL, env=job_environment(os.environ)
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
        raise RuntimeError(f"code-bridge delegation failed: {detail}")
    row = json.loads(result.stdout.strip().splitlines()[-1])
    return str(row.get("job_id") or row["id"])


def _pipeline(o: dict[str, Any]) -> str:
    title = o.get("title")
    if title is not None:
        if not title.strip():
            raise ValueError("title must not be empty")
        if "\n" in title or "\r" in title:
            raise ValueError("title must be one line")
        if len(title) > 160:
            raise ValueError("title must be at most 160 characters")
    _require_lazytools_origin(Path(o["repo"]))
    if o.get("tier"):
        raise ValueError("pipeline delegation cannot safely route the reviewer by tier")
    selected = [key for key in ("model", "effort") if o.get(key)]
    if selected:
        raise ValueError(
            f"pipeline delegation does not accept {', '.join(selected)}; the reviewer uses its own defaults"
        )
    if o.get("pr") and not o.get("engine"):
        o["engine"] = _producing_engine(int(o["pr"]))
        if not o["engine"]:
            raise ValueError("engine is required when landing a PR that was not produced in this pipeline workspace")
    if o["where"] == "cloud" and o.get("engine") not in (None, "codex"):
        raise ValueError("cloud pipelines currently support only the Codex writer")
    gate = Path(os.getenv("LAZYTOOLS_PIPELINE_GATE", "")).expanduser().absolute()
    if not gate.is_file():
        raise ValueError("Set LAZYTOOLS_PIPELINE_GATE to an existing versioned safe_merge.sh")
    o["gate"] = str(gate)
    if o["where"] == "cloud":
        try:
            o["cloud_environment"] = resolve_cloud_environment(
                os.getenv("LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT"), Path(o["repo"])
            )
        except ConfigurationError as error:
            raise ValueError(str(error)) from None
    run = str(o["pr"] or f"delegate-{uuid.uuid4().hex[:12]}")
    root = workspace() / ".runs" / "delegate" / run
    root.mkdir(parents=True, exist_ok=True)
    brief = root / "brief.md"
    brief.write_text(o["task"], encoding="utf-8")
    spec = root / "launch.json"
    spec.write_text(json.dumps({**o, "run": run, "brief": str(brief), "workspace": str(workspace())}), encoding="utf-8")
    (root / "status.json").write_text(json.dumps({"status": "starting"}), encoding="utf-8")
    _spawn_detached(
        [sys.executable, "-m", "lazytools.delegate.pipeline_worker", str(spec)],
        root / "worker.log",
        env=dict(os.environ),
        cwd=Path(o["repo"]),
    )
    return run


def _require_lazytools_origin(repo: Path) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"], text=True, capture_output=True
    )
    url = result.stdout.strip() if result.returncode == 0 else ""
    normalized = url.rstrip("/").removesuffix(".git")
    exact = {
        "git@github.com:selvaz/LazyTools",
        "ssh://git@github.com/selvaz/LazyTools",
        "https://github.com/selvaz/LazyTools",
    }
    if normalized not in exact:
        raise ValueError("pipeline delegation currently supports only the selvaz/LazyTools origin")


def _producing_engine(pr: int) -> str | None:
    """Recover the author engine from the durable produce run, when available."""
    from lazybridge import Store

    for state in (workspace() / ".runs" / "produce").glob("*/state.sqlite"):
        with Store(db=str(state)) as store:
            outcome = store.read("outcome")
            if isinstance(outcome, dict) and outcome.get("pr") == pr:
                binding = store.read("binding")
                if isinstance(binding, dict):
                    if binding.get("engine") in ("codex", "claude"):
                        return str(binding["engine"])
                    if "engine" not in binding and "writer" not in binding:
                        return "codex"  # cloud produce bindings omit both keys
    return None
