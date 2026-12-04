from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("changelog_assemble", ROOT / "tools" / "changelog_assemble.py")
changelog_assemble = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(changelog_assemble)

CHANGELOG = """# Changelog

Intro.

---

## [Unreleased]

### Added
- Old added (≥ 1).

### Fixed
- Old fixed,
  continued.

## [0.1.0] - 2026-01-01

### Added
- First.
"""

RELEASE = ["--release", "0.2.0", "--date", "2026-02-03"]

SECTION = """## [0.2.0] - 2026-02-03

### Added
- Old added (≥ 1).
- New added a.
- New added b.

### Changed
- New changed.

### Fixed
- Old fixed,
  continued.
- New fixed.

### Removed
- New removed.
"""


def _repo(tmp_path: Path, fragments: dict[str, str], changelog: str = CHANGELOG) -> Path:
    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8", newline="\n")
    (tmp_path / "changelog.d").mkdir()
    for name, body in fragments.items():
        (tmp_path / "changelog.d" / name).write_text(body, encoding="utf-8", newline="\n")
    return tmp_path


def _run(repo: Path, *args: str) -> int:
    return changelog_assemble.main(["--root", str(repo), *args])


def _snapshot(repo: Path) -> dict[str, bytes]:
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file()}


FRAGMENTS = {
    "b.added.md": "- New added b.\n",
    "a.added.md": "- New added a.\n",
    "c.fixed.md": "- New fixed.\n",
    "d.removed.md": "- New removed.\n",
    "e.changed.md": "- New changed.\n",
}


def test_valid_fragments_pass_check_and_are_listed(tmp_path, capsys):
    repo = _repo(
        tmp_path,
        {
            "pr-1.added.md": "- One,\n  wrapped.\n\n  Second paragraph.\n- Two.\n",
            "v1.2.fixed.md": "﻿* Star bullet.\r\n",
            "README.md": "Not a fragment.\n",
            ".gitkeep": "",
        },
    )
    assert _run(repo, "--check") == 0
    capsys.readouterr()
    assert _run(repo) == 0
    assert capsys.readouterr().out.splitlines() == ["changelog.d/pr-1.added.md", "changelog.d/v1.2.fixed.md"]


def test_check_without_fragment_directory_passes(tmp_path):
    assert _run(tmp_path, "--check") == 0


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("x.security.md", "- Bad section.\n"),
        ("x.Added.md", "- Bad case.\n"),
        ("added.md", "- No id.\n"),
        (".added.md.bak", "- Hidden files are ignored, see below.\n"),
        ("x.added.txt", "- Bad suffix.\n"),
        ("x.added.md", ""),
        ("x.added.md", "\n  \n"),
        ("x.added.md", "Plain prose.\n"),
        ("x.added.md", "### Added\n- Heading.\n"),
        ("x.added.md", "- Fine.\nUnindented trailer.\n"),
        ("x.added.md", "  - Indented first bullet.\n"),
        ("x.added.md", "- \n"),
    ],
)
def test_bad_fragment_fails_check(tmp_path, capsys, name, body):
    repo = _repo(tmp_path, {name: body})
    expected = 0 if name.startswith(".") else 1
    assert _run(repo, "--check") == expected
    assert (name in capsys.readouterr().err) is bool(expected)


def test_non_utf8_fragment_fails_check(tmp_path, capsys):
    repo = _repo(tmp_path, {})
    (repo / "changelog.d" / "x.added.md").write_bytes(b"- caf\xe9\n")
    assert _run(repo, "--check") == 1
    assert "x.added.md" in capsys.readouterr().err


def test_release_merges_unreleased_in_order_and_removes_fragments(tmp_path):
    repo = _repo(tmp_path, {**FRAGMENTS, "README.md": "Keep me.\n"})
    assert _run(repo, *RELEASE) == 0
    expected = (
        "# Changelog\n\nIntro.\n\n---\n\n## [Unreleased]\n\n"
        + SECTION
        + "\n## [0.1.0] - 2026-01-01\n\n### Added\n- First.\n"
    )
    assert (repo / "CHANGELOG.md").read_bytes() == expected.encode()
    assert [p.name for p in (repo / "changelog.d").iterdir()] == ["README.md"]


def test_release_keeps_preamble_and_other_subsections(tmp_path):
    changelog = (
        "# Changelog\n\n## [Unreleased]\n\nRequires X >= 2.\n\n### Security\n- Hardened.\n\n"
        "### Added\n- One.\n\n### Added\n- Two.\n"
    )
    repo = _repo(tmp_path, {"a.fixed.md": "- Three.\n"}, changelog)
    assert _run(repo, *RELEASE) == 0
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == (
        "# Changelog\n\n## [Unreleased]\n\n## [0.2.0] - 2026-02-03\n\nRequires X >= 2.\n\n"
        "### Added\n- One.\n- Two.\n\n### Fixed\n- Three.\n\n### Security\n- Hardened.\n"
    )


def test_release_without_fragments_folds_unreleased(tmp_path):
    repo = _repo(tmp_path, {})
    assert _run(repo, *RELEASE) == 0
    text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]\n\n## [0.2.0] - 2026-02-03\n\n### Added\n- Old added" in text


def test_release_preserves_crlf(tmp_path):
    repo = _repo(tmp_path, FRAGMENTS)
    path = repo / "CHANGELOG.md"
    path.write_bytes(CHANGELOG.replace("\n", "\r\n").encode())
    assert _run(repo, *RELEASE) == 0
    data = path.read_bytes()
    assert data.count(b"\n") == data.count(b"\r\n")


def test_preview_prints_section_and_writes_nothing(tmp_path, capsys):
    repo = _repo(tmp_path, FRAGMENTS)
    before = _snapshot(repo)
    assert _run(repo, "--preview", *RELEASE) == 0
    assert capsys.readouterr().out == SECTION
    assert _run(repo, "--preview") == 0
    assert capsys.readouterr().out == SECTION.replace("[0.2.0] - 2026-02-03", "[Unreleased]")
    assert _snapshot(repo) == before


@pytest.mark.parametrize(
    "args",
    [
        ["--release", "0.2.0"],
        ["--date", "2026-02-03"],
        ["--release", "v0.2.0", "--date", "2026-02-03"],
        ["--release", "0.2.0", "--date", "2026-02-30"],
        ["--release", "0.2.0", "--date", "20260203"],
        ["--release", "0.1.0", "--date", "2026-02-03"],
        ["--check", *RELEASE],
    ],
)
def test_bad_release_arguments_write_nothing(tmp_path, args):
    repo = _repo(tmp_path, FRAGMENTS)
    before = _snapshot(repo)
    try:
        code = _run(repo, *args)
    except SystemExit as exc:
        code = exc.code
    assert code != 0
    assert _snapshot(repo) == before


@pytest.mark.parametrize(
    ("fragments", "changelog"),
    [
        ({**FRAGMENTS, "z.oops.md": "- Bad.\n"}, CHANGELOG),
        (FRAGMENTS, "# Changelog\n"),
        ({}, "# Changelog\n\n## [Unreleased]\n"),
    ],
    ids=["bad-fragment", "no-unreleased-heading", "nothing-to-release"],
)
def test_unreleasable_repo_writes_nothing(tmp_path, fragments, changelog):
    repo = _repo(tmp_path, fragments, changelog)
    before = _snapshot(repo)
    assert _run(repo, *RELEASE) == 1
    assert _snapshot(repo) == before


def test_repository_fragments_and_changelog_assemble():
    assert changelog_assemble.main(["--check"]) == 0
    assert changelog_assemble.main(["--preview"]) == 0
