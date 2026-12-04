"""Assemble ``changelog.d/<id>.<section>.md`` fragments into CHANGELOG.md.

    python tools/changelog_assemble.py                      # list fragments
    python tools/changelog_assemble.py --check              # validate them
    python tools/changelog_assemble.py --preview            # print the next section
    python tools/changelog_assemble.py --release 1.2.3 --date 2026-01-31

``--release`` moves the entries under ``## [Unreleased]`` and all fragments into
a new version section, then deletes the fragments. Stdlib only.
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
from pathlib import Path

SECTIONS = ("added", "changed", "fixed", "removed")
FRAGMENT_DIR = "changelog.d"
UNRELEASED = "## [Unreleased]"
_NAME = re.compile(rf"[A-Za-z0-9][A-Za-z0-9._-]*\.({'|'.join(SECTIONS)})\.md")
_BULLET = re.compile(r"[-*] +\S")


class ChangelogError(Exception):
    pass


def fragment_paths(root: Path) -> list[Path]:
    """Every entry of the fragment directory except its README and hidden files."""
    directory = root / FRAGMENT_DIR
    if not directory.is_dir():
        return []
    return sorted(
        (p for p in directory.iterdir() if p.name != "README.md" and not p.name.startswith(".")),
        key=lambda p: p.name,
    )


def read_fragment(path: Path) -> tuple[str, list[str]]:
    """Return ``(section, lines)``, or raise ChangelogError naming the fragment."""
    where = f"{FRAGMENT_DIR}/{path.name}"
    match = _NAME.fullmatch(path.name)
    if not match or not path.is_file():
        raise ChangelogError(f"{where}: name must be <id>.<{'|'.join(SECTIONS)}>.md")
    try:
        lines = _trim(path.read_text(encoding="utf-8-sig").split("\n"))
    except UnicodeDecodeError:
        raise ChangelogError(f"{where}: not valid UTF-8") from None
    if not lines:
        raise ChangelogError(f"{where}: empty")
    for index, line in enumerate(lines):
        continuation = index > 0 and line[:1] in ("", " ", "\t")
        if not (_BULLET.match(line) or continuation):
            raise ChangelogError(f"{where}: expected '- ' bullets or indented continuation lines, got {line!r}")
    return match.group(1), lines


def read_fragments(root: Path) -> tuple[dict[str, list[str]], list[Path], list[str]]:
    """Return bullet lines by section, the fragments read, and the errors."""
    entries: dict[str, list[str]] = {}
    used: list[Path] = []
    errors: list[str] = []
    for path in fragment_paths(root):
        try:
            section, lines = read_fragment(path)
        except ChangelogError as exc:
            errors.append(str(exc))
            continue
        entries.setdefault(section.capitalize(), []).extend(lines)
        used.append(path)
    return entries, used, errors


def _trim(lines: list[str]) -> list[str]:
    """Strip trailing whitespace and surrounding blank lines."""
    lines = [line.rstrip() for line in lines]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def split_changelog(text: str) -> tuple[list[str], list[str], list[str]]:
    """Split into the lines before the [Unreleased] heading, its body, and the rest."""
    lines = text.split("\n")
    start = next((i for i, line in enumerate(lines) if line.rstrip() == UNRELEASED), None)
    if start is None:
        raise ChangelogError(f"CHANGELOG.md: no '{UNRELEASED}' heading")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[:start], lines[start + 1 : end], lines[end:]


def build_section(heading: str, unreleased: list[str], fragments: dict[str, list[str]]) -> list[str]:
    """Merge the [Unreleased] body and the fragments under ``heading``."""
    preamble: list[str] = []
    blocks: list[tuple[str, list[str]]] = []
    for line in unreleased:
        if line.startswith("### "):
            blocks.append((line[4:].strip().capitalize(), []))
        else:
            (blocks[-1][1] if blocks else preamble).append(line)
    entries: dict[str, list[str]] = {}
    for name, lines in blocks:  # a repeated subsection (a past bad merge) is joined
        entries[name] = entries.get(name, []) + _trim(lines)
    for name, lines in fragments.items():
        entries[name] = entries.get(name, []) + lines

    # The four fragment sections first, then any other one already in [Unreleased].
    order = [name.capitalize() for name in SECTIONS]
    order += [name for name in entries if name not in order]
    out = [heading]
    if _trim(preamble):
        out += ["", *_trim(preamble)]
    for name in order:
        if entries.get(name):
            out += ["", f"### {name}", *entries[name]]
    return out


def assemble(root: Path, version: str | None, date: str | None, *, write: bool) -> str:
    """Return the new section; with ``write``, also update CHANGELOG.md and delete the fragments."""
    fragments, used, errors = read_fragments(root)
    if errors:
        raise ChangelogError("\n".join(errors))
    changelog = root / "CHANGELOG.md"
    raw = changelog.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    before, unreleased, after = split_changelog(raw.replace("\r\n", "\n"))
    if version and any(line.startswith(f"## [{version}]") for line in before + after):
        raise ChangelogError(f"CHANGELOG.md: version {version} already has a section")
    heading = f"## [{version}] - {date}" if version else UNRELEASED
    section = build_section(heading, unreleased, fragments)
    if write:
        if len(section) == 1:
            raise ChangelogError("nothing to release: no fragments and [Unreleased] is empty")
        lines = [*before, UNRELEASED, "", *section, ""]
        text = "\n".join(lines + after if after else lines)
        changelog.write_bytes(text.replace("\n", newline).encode("utf-8"))
        for path in used:
            path.unlink()
    return "\n".join(section) + "\n"


def _version(value: str) -> str:
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise argparse.ArgumentTypeError(f"expected X.Y.Z, got {value!r}")
    return value


def _date(value: str) -> str:
    try:
        valid = datetime.date.fromisoformat(value).isoformat() == value
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {value!r}")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List, check and release changelog fragments.")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1], help="repository root")
    parser.add_argument("--check", action="store_true", help="validate the fragments")
    parser.add_argument("--preview", action="store_true", help="print the assembled section without writing")
    parser.add_argument("--release", type=_version, metavar="X.Y.Z", help="write the release section")
    parser.add_argument("--date", type=_date, metavar="YYYY-MM-DD", help="release date")
    args = parser.parse_args(argv)
    if bool(args.release) != bool(args.date):
        parser.error("--release and --date go together")
    if args.check and (args.preview or args.release):
        parser.error("--check cannot be combined with --preview or --release")
    # Entries are not ASCII-only; a Windows console or pipe may default to a legacy code page.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    if args.check:
        _, used, errors = read_fragments(args.root)
        for error in errors:
            print(error, file=sys.stderr)
        if not errors:
            print(f"{len(used)} changelog fragment(s) OK")
        return 1 if errors else 0
    if not (args.preview or args.release):
        for path in fragment_paths(args.root):
            print(f"{FRAGMENT_DIR}/{path.name}")
        return 0
    try:
        section = assemble(args.root, args.release, args.date, write=not args.preview)
    except (ChangelogError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(section if args.preview else f"released {args.release} into CHANGELOG.md", end="" if args.preview else "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
