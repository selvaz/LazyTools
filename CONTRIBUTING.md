# Contributing

## Changelog fragments

Do not edit `CHANGELOG.md` in a feature PR. Add `changelog.d/<id>.<section>.md` instead,
where `<id>` is unique to the PR (e.g. the branch name) and `<section>` is `added`,
`changed`, `fixed` or `removed`. The body is Markdown `- ` bullets; indent continuation lines.
Check with `python tools/changelog_assemble.py --check`; `--preview` shows the next section.
At release, `--release X.Y.Z --date YYYY-MM-DD` folds fragments and `[Unreleased]` into `CHANGELOG.md`.
