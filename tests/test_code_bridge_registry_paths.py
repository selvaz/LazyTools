from pathlib import Path

import pytest

from lazytools.code_bridge import _registry


def test_registry_path_defaults_and_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_registry.DB_ENV_VAR, raising=False)
    projects = tmp_path / "projects.sqlite"
    assert _registry._registry_path(str(projects)) == projects
    assert _registry._registry_path(":memory:") is None
    monkeypatch.setenv(_registry.DB_ENV_VAR, str(tmp_path / "registry.sqlite"))
    assert _registry._registry_path(str(projects)) == tmp_path / "registry.sqlite"


def test_isolated_path_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_registry.DB_ENV_VAR, raising=False)
    job_db = tmp_path / "jobs.sqlite"
    assert _registry.isolated_path(None, None) is None
    assert _registry.isolated_path(job_db, None) == tmp_path / "jobs.registry.sqlite"
    monkeypatch.setenv(_registry.DB_ENV_VAR, str(tmp_path / "env.sqlite"))
    assert _registry.isolated_path(job_db, None) == tmp_path / "env.sqlite"
    assert _registry.isolated_path(job_db, tmp_path / "explicit.sqlite") == tmp_path / "explicit.sqlite"
