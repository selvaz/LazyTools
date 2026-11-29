"""Merge a repository's default branch into a pull-request head branch."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from lazytools.code_bridge import _gh
from lazytools.code_bridge._cloud import CloudError

_GH_CREDENTIALS = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")


def _credential_args() -> tuple[str, ...]:
    if shutil.which("gh") is None:
        raise CloudError("GitHub CLI (gh) is required to authenticate the PR update clone and push")
    return _GH_CREDENTIALS


def _git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        process = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    except OSError as exc:
        raise CloudError(f"could not start git: {exc}") from exc
    if check and process.returncode:
        detail = (process.stderr or process.stdout).strip()[:2000]
        raise CloudError(f"git {args[0]} exited {process.returncode}: {detail}")
    return process


def _pull(repo: str, pr: int) -> dict[str, Any]:
    payload = _gh._json("api", f"repos/{repo}/pulls/{pr}")
    if not isinstance(payload, dict):
        raise CloudError(f"gh api returned unexpected data for PR #{pr}")
    try:
        base_repo, head_repo = payload["base"]["repo"], payload["head"]["repo"]
        values = {
            "default": base_repo["default_branch"],
            "base_url": base_repo["clone_url"],
            "head": payload["head"]["ref"],
            "head_url": head_repo["clone_url"],
            "same_repo": base_repo["full_name"].casefold() == head_repo["full_name"].casefold(),
        }
    except (KeyError, TypeError, AttributeError) as exc:
        raise CloudError(f"gh api returned incomplete repository data for PR #{pr}") from exc
    if not all(isinstance(value, str) and value for key, value in values.items() if key != "same_repo"):
        raise CloudError(f"gh api returned incomplete repository data for PR #{pr}")
    return values


def update_pull_request(repo: str, pr: int) -> dict[str, object]:
    """Merge the base repository's default branch into ``repo#pr`` in a scratch clone."""
    pull = _pull(repo, pr)
    head, default = str(pull["head"]), str(pull["default"])
    if pull["same_repo"] and head == default:
        raise CloudError(f"refusing to push the default branch {default}")

    result: dict[str, object] = {"repo": repo, "pr": pr, "status": "up-to-date", "conflicts": []}
    credentials = _credential_args()
    with tempfile.TemporaryDirectory(prefix="lazytools-pr-update-") as raw:
        root = Path(raw) / "repo"
        _git(*credentials, "clone", "--no-checkout", str(pull["head_url"]), str(root))
        _git("fetch", "origin", f"refs/heads/{head}:refs/remotes/origin/{head}", cwd=root)
        _git("checkout", "-B", head, f"refs/remotes/origin/{head}", cwd=root)
        _git("fetch", str(pull["base_url"]), f"refs/heads/{default}:refs/remotes/upstream/{default}", cwd=root)
        upstream = f"refs/remotes/upstream/{default}"
        if _git("merge-base", "--is-ancestor", upstream, "HEAD", cwd=root, check=False).returncode == 0:
            return result

        _git("config", "user.name", "lazytools-code-bridge", cwd=root)
        _git("config", "user.email", "lazytools-code-bridge@localhost", cwd=root)
        merged = _git("merge", "--no-ff", "--no-edit", upstream, cwd=root, check=False)
        if merged.returncode:
            conflicts = _git("diff", "--name-only", "--diff-filter=U", "-z", cwd=root).stdout
            paths = sorted(path for path in conflicts.split("\0") if path)
            if not paths:
                detail = (merged.stderr or merged.stdout).strip()[:2000]
                raise CloudError(f"git merge exited {merged.returncode}: {detail}")
            result.update(status="conflict", conflicts=paths)
            return result

        _git(*credentials, "push", "origin", f"HEAD:refs/heads/{head}", cwd=root)
        result["status"] = "updated"
        return result


__all__ = ["update_pull_request"]
