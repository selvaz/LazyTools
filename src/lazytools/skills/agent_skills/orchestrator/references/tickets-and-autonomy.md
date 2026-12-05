# Tickets, classes and autonomy

Source: `src/lazytools/code_bridge/_coder_actions.py` (`TICKET_COMMANDS`, `OWNER_CLASSES`), `_coder.py`, `autonomy_presets.toml`, `docs/code-bridge.md` "Coder approval cards" and "Autonomy modes". Classifier classes and autonomy rules verified 2026-12-05 (LazyTools `adad7fc`, v0.18.3).

## How a request is decided

1. A job asks to run a command or edit a file outside its native sandbox.
2. The bridge classifies it into a **class** (table below). Compound commands (`a; b`, one PowerShell `-Command` or `cmd /c` wrapper) are split; each segment must be covered, and `cd` only inside the checkout.
3. If a live **card** for that class matches (path, branch, network), it is approved at once and a receipt is recorded (`status JOB --json` shows actor, mode, class, match reason).
4. Otherwise a **ticket** is filed: `pending` lists it; the job waits (that is not a stall).
5. The CEO (`--ceo` / `bridge_approve`) may approve only a class the owner's policy delegates to the CEO in the current mode **and** backed by a live owner card; otherwise "owner decision required". Reject is always allowed. Unanswered tickets expire as rejection after the TTL (4 h default).

## Classes

| Class | Typical commands | Who decides by default |
|---|---|---|
| `git_local` | explicit-path `git add`, `git commit`, `git merge origin/BRANCH` into the job branch | card (routine) |
| `git_push_job_branch` | `git push origin JOB_BRANCH` from the job checkout | card (routine) |
| `gh_pr_create` | `gh pr create` for the checkout's repo with safe flags | card (routine) |
| `checks_in_checkout` | `python -m pytest/ruff/mypy` on checkout paths; read-only `git status/log/diff/show/grep`, `cat`, `ls`, `head`, `tail`, `find`, `wc`, `sed -n`; `rm` inside the job temp dir | card (routine) |
| `edit_in_checkout` | native Write/Edit/MultiEdit/NotebookEdit inside the job checkout or temp dir (not `.git`, not paths that leave the root) | card in `solo-dev` supervised, and in `total` mode |
| `workspace_tools` | directory creation, `git worktree` | sensitive: total mode only |
| `network_other` | `git fetch`, `git ls-remote`, `git clone`, `gh` reads, `curl` | sensitive: total mode only |
| `package_install` | `pip install`, `npm install` (isolated wheel-only installs into a new target can be delegated) | sensitive: total mode only |
| `checkout_local` | untracked-path deletion inside the checkout (including directories), `git rm --cached`, and explicit-path restore/checkout; paths cannot cross links or `.git` | delegated to the CEO in supervised mode |
| `delete_files` | tracked worktree deletion and deletes the classifier does not accept as `checkout_local` | owner-only in practice; whatever remains in this class is not CEO-approved |
| `gh_pr_merge` | `gh pr merge` | Never approve a merge through a job. The lead merges by hand, except the dispatcher may auto-merge under its separately issued owner merge card (section 4 of SKILL.md). |
| `push_default_branch` | `git push` to the default branch | owner in `with-production`; never approve |
| `production_task` | `schtasks`, `Start-ScheduledTask`, paths under production directories | owner in `with-production`; never approve |
| `payment_or_external_post` | `gh pr comment`, `gh issue comment`, `gh issue create` | **always owner** (floor in every preset) |
| `unknown` | anything not recognised (`python -c`, scripts, unscoped installs, writes to external paths) | **always owner** |

## Presets and modes (owner sets them; you only read them)

| Preset | Supervised mode delegates | Owner-only floor (also in total mode) |
|---|---|---|
| `with-production` (default on first setup) | `git_local`, `git_push_job_branch`, `gh_pr_create`, `checks_in_checkout`, `checkout_local` | `production_task`, `payment_or_external_post`, `delete_files`, `push_default_branch`, `unknown` |
| `solo-dev` | the five above + `edit_in_checkout` | `unknown`, `payment_or_external_post` |

`total` mode delegates every class outside the floor. Read the current setting: `lazytools-code-bridge approver-credential autonomy --show` (owner shell; reading is harmless, setting needs the owner credential). A mode or preset change re-issues the cards; running jobs keep their old copies, new jobs get the new hand.

## Cards act before you see anything

A command a live card covers is approved automatically; no ticket reaches you, so your decision rules cannot intercept it. Before unattended work, read the owner's setting (`approver-credential autonomy --show`) and check that its automatic permissions fit the task; for anything near production, the safe setting is `with-production` in `supervised` mode. If it does not fit, tell the owner before dispatching. A CEO decision (approve or reject) also needs a readable registry credential; if it fails for that reason, escalate.

## CEO decision rules (stricter than what the tool would allow)

Approve only when all hold:
- the command is what the task needs (read `command`, not `gist`);
- it acts inside the job checkout or temp dir, on the job branch;
- it is reversible or local (no remote side effect beyond the job branch and its PR).

Always reject, with an actionable reason, and report to the owner when the job needs it:
- `git push --force`, `rebase -i` or any rewrite of pushed commits; push to the default branch;
- merges of PRs; `gh pr comment`/issue posts; payments; anything external;
- anything touching production (scheduled tasks, live databases, runtime folders, production envs);
- installs into shared environments; deletes outside the checkout;
- `git add -A` / `git add .` (ask for explicit paths);
- commands you cannot fully read or parse.

When a class keeps producing tickets for routine work, do not loop approving: note it as a friction (the card set is missing a rule) and tell the owner.
