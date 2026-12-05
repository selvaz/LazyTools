"""Cross-platform helpers for code-bridge subprocess tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest


def write_python_executable(
    directory: Path,
    name: str,
    source: str,
    *,
    platform: str | None = None,
) -> Path:
    """Write a Python fake executable and return its platform launcher.

    Windows cannot execute extensionless shebang scripts.  Keep the Python
    implementation separate there and invoke it through a ``.cmd`` shim.
    ``platform`` is injectable so the Windows output is covered on Linux CI.
    """
    directory.mkdir(parents=True, exist_ok=True)
    platform = os.name if platform is None else platform
    if platform == "nt":
        script = directory / f"{name}.py"
        script.write_text(source, encoding="utf-8")
        launcher = directory / f"{name}.cmd"
        launcher.write_text(
            f'@echo off\n"{sys.executable}" "%~dp0{name}.py" %*\n',
            encoding="utf-8",
        )
        return launcher

    launcher = directory / name
    launcher.write_text(f"#!{sys.executable}\n" + source, encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


def write_native_python_executable(directory: Path, name: str, source: str) -> Path:
    """Write a Python fake that a bare ``subprocess`` call to ``name`` finds on PATH.

    Windows process creation completes a bare name only with ``.exe``, so a
    ``.cmd`` shim loses to a real executable later on PATH.  Build a native
    launcher there, using the one bundled with pip.
    """
    if os.name != "nt":
        return write_python_executable(directory, name, source)
    try:
        from pip._vendor.distlib.scripts import ScriptMaker
    except ImportError:
        pytest.skip("pip's vendored distlib is unavailable: cannot build a native launcher")

    source_dir = directory / "src"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / name).write_text("#!python\n" + source, encoding="utf-8")
    maker = ScriptMaker(str(source_dir), str(directory), add_launchers=True)
    maker.executable = sys.executable
    maker.make(name)
    return directory / f"{name}.exe"


def preserve_windows_shell_environment(env: dict[str, str]) -> dict[str, str]:
    """Add Windows shell-discovery variables to an intentionally small env."""
    for name in ("COMSPEC", "SYSTEMROOT"):
        if name in os.environ:
            env.setdefault(name, os.environ[name])
    return env


PUBLICATION_REMOTE = "https://github.com/example/publication.git"
FAKE_GH = """
import json, os, subprocess, sys
from datetime import UTC, datetime
from pathlib import Path

state_path = Path(os.environ["FAKE_GH_STATE"])
state = json.loads(state_path.read_text()) if state_path.exists() else {"prs": [], "comments": []}
args = sys.argv[1:]

def sha(branch):
    return subprocess.check_output(
        ["git", "--git-dir", os.environ["FAKE_GH_BARE"], "rev-parse", "refs/heads/" + branch],
        text=True,
    ).strip()

if args[0] == "repo":
    assert args == ["repo", "view", "github.com/example/publication", "--json", "defaultBranchRef"]
    branch = os.environ.get("FAKE_GH_DEFAULT_BRANCH", "main")
    ref = None if os.environ.get("FAKE_GH_DEFAULT_BRANCH_MISSING") else {"name": branch}
    print(json.dumps({"defaultBranchRef": ref}))
    sys.exit(0)
if args[0] == "api":
    if args[1] == "graphql":
        fields = dict(arg.split("=", 1) for arg in args[2:] if "=" in arg)
        assert "object(oid: $sha)" in fields["query"] and "pullRequest(number: $number)" in fields["query"]
        assert fields["owner"] == "example" and fields["name"] == "publication"
        pr = state["prs"][int(fields["number"]) - 1]
        head = state.get("ci_head") or sha(pr["headRefName"])
        assert fields["sha"] == sha(pr["headRefName"])
        rollup = state["ci_rollups"].pop(0)
        state_path.write_text(json.dumps(state))
        print(json.dumps({"data": {"repository": {"pullRequest": {"headRefOid": head},
                         "object": {"oid": fields["sha"], "statusCheckRollup": rollup}}}}))
        sys.exit(0)
    assert args[1:8] == ["--hostname", "github.com", "--method", "GET", "--paginate", "--slurp",
                         "repos/example/publication/pulls"]
    assert args[8] == args[10] == "-f" and args[11] == "state=all"
    head = args[9].removeprefix("head=example:")
    print(json.dumps([[
        {"number": pr["number"], "html_url": pr["url"], "state": pr["state"].lower(), "draft": pr["isDraft"],
         "head": {"ref": head, "repo": {"full_name": "example/fork" if pr["isCrossRepository"] else "example/publication"}},
         "base": {"ref": pr["baseRefName"]}}
        for pr in reversed(state["prs"]) if pr["headRefName"] == head
    ]]))
    sys.exit(0)
assert args[0] == "pr"
assert args[args.index("--repo") + 1] == "github.com/example/publication"
if args[1] == "create":
    assert "--draft" in args
    head = args[args.index("--head") + 1]
    base = args[args.index("--base") + 1]
    assert not any(pr["headRefName"] == head and pr["state"] == "OPEN" and not pr["isCrossRepository"]
                   for pr in state["prs"])
    number = len(state["prs"]) + 1
    url = f"https://github.com/example/publication/pull/{number}"
    actual_head = sha(head)
    state["prs"].append({
        "number": number, "url": url, "headRefName": head, "baseRefName": base,
        "headRefOid": os.environ.get("FAKE_GH_HEAD") or actual_head,
        "headAtCreation": actual_head, "baseRefOid": sha(base),
        "isDraft": not os.environ.get("FAKE_GH_NON_DRAFT"), "isCrossRepository": False, "state": "OPEN",
        "createdAt": datetime.now(UTC).isoformat(timespec="seconds"),
    })
    print(url)
elif args[1] == "view":
    pr = state["prs"][int(args[2]) - 1]
    actual_head = sha(pr["headRefName"]) if pr["headRefOid"] == pr["headAtCreation"] else pr["headRefOid"]
    if state.get("stale_head_reads"):
        actual_head = state["stale_head_reads"].pop(0)
    print(json.dumps({**pr, "headRefOid": actual_head}))
elif args[1] == "comment":
    assert "--body-file" in args and args[args.index("--body-file") + 1] == "-"
    state["comments"].append(sys.stdin.read())
else:
    raise AssertionError(args)
state_path.write_text(json.dumps(state))
"""
