"""Regression tests for importing the MCP server without its optional extra."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_mcp_server_imports_without_mcp_extra() -> None:
    script = textwrap.dedent(
        """
        import importlib.abc
        import sys

        class BlockMCPExtra(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == "anyio" or fullname.startswith("anyio."):
                    raise ModuleNotFoundError(f"blocked optional dependency: {fullname}")
                if fullname == "mcp" or fullname.startswith("mcp."):
                    raise ModuleNotFoundError(f"blocked optional dependency: {fullname}")
                return None

        sys.meta_path.insert(0, BlockMCPExtra())
        import lazytools.mcp_server
        import lazytools.mcp_server.server
        """
    )
    pythonpath = os.pathsep.join(filter(None, (str(ROOT / "src"), os.environ.get("PYTHONPATH"))))

    subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": pythonpath},
    )
