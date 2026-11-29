---
name: orchestrator
description: Operating manual for the Lazy orchestrator (LazyTools projects board + dispatcher + code bridge + approval cards and tickets), for an agent starting from zero - typically a sub-agent "department head" (a mini CEO) that must turn a goal into a project and have Codex/Claude agents, local or cloud, execute it unattended. Covers the whole cycle - reading and updating the official board/Gantt, creating projects and tasks with contracts, dependencies, touches, checks, acceptance criteria and dates, dispatching (local/cloud/auto), following events, deciding tickets (what a CEO may approve, what is owner-only), verification and contract acceptance, review rules, landing PRs, closing tasks, releases - through either the lazytools-orchestration-mcp tools or the lazytools-code-bridge / lazytools-projects CLI and Python API, with a side-by-side equivalence table. Not for a single quick edit (do it directly) and never for production changes (owner only).
---

# Orchestrator

One model, two equivalent interfaces (MCP tools, or CLI + Python):

```
project (draft) --review+promote--> board of tasks --dispatcher--> jobs (Codex/Claude, local or cloud)
      ^                                   |                             |
      | revise / edit / schedule          | events, tickets, cards      v
      +------- close / mark landed <------+---- checks, review <--- branch / PR --> land (lead only)
```

- **Board** = the projects store (a SQLite file). It is the official record. Trial boards are scaffolding.
- **Dispatcher** = runs every `todo` task whose dependencies are `done`, within real capacity (local engine slots, cloud limits), never two tasks with overlapping `touches` at once, retries system failures once (work preserved), runs the task `checks` after the job (failing checks get repair attempts, then a tier escalation), publishes a branch `dispatch/<project>/<task>`, and with `--land` pushes it and opens the PR.
- **Cards** = owner-issued standing approvals for routine actions. Anything a card does not cover becomes a **ticket** that you (CEO) or the owner decide.

Every name below exists in LazyTools `main` (verified 2026-11-28). Exact signatures: `references/tools-and-commands.md`. MCP <-> CLI/Python map and known gaps: `references/equivalence.md`. Tickets, classes, presets: `references/tickets-and-autonomy.md`. Lessons: `references/lessons.md`. When this file and `--help` disagree, `--help` wins; report the difference.

## 0. Setup check (once per session, 2 minutes)

1. **Which stores?** All store paths absolute and identical in the server environment and in every shell (the dispatcher is a detached child process). Every command must see the same three stores: projects (`LAZYTOOLS_PROJECTS_STORE_DB`), bridge jobs (`LAZYTOOLS_CODE_BRIDGE_DB` or `--db`), approval registry. Registry = `--registry-db` if given; else `<stem>.registry.sqlite` beside an explicit `--db` **flag** (the env var does not count); else the projects store. Without `--registry-db`, `approve`/`reject` also search the registry recorded on each job. MCP tools read only the environment the server started with and cannot pass `--registry-db` (Gap G14): an MCP-started dispatcher, its doctor and its jobs use the default registry, so the owner's cards and autonomy preset must be provisioned **there**, or `dispatch_start` fails with doctor errors `coder-hand-missing` / `autonomy-preset-missing` / `approver-credential-missing`.
2. **MCP server on a real file store?** An empty `projects_list(owner="all")` proves nothing (empty store or the in-memory fallback). Check a project you know exists with `projects_get(ID)`; on a fresh setup, create a draft and confirm it survives a server restart. `dispatch_start` refuses an in-memory store.
3. **Which board will you write to?** You cannot read the MCP server's environment, and `dispatch_start` passes the server's projects store to the dispatcher. If the project list shows the official projects and you are running a trial, stop: trials never run on the official store.
4. **Write tools present?** Writers (`dispatch_start`, `projects_create`, `bridge_approve`, ...) need the server started with `--allow-unsafe`, and no `projects_task_principal` in its `--config` (that hides every projects writer except `projects_edit_task` / `projects_mark_landed`). Verification tools (`projects_accept_verification`, `projects_request_rework`, `projects_close_accepted_task`, pause/resume/close, retire/reopen) appear only with `LAZYTOOLS_PROJECTS_TOOLS=full`. List what you have before planning around it.
5. **Code is current?** The dispatcher and jobs import LazyTools from wherever `PYTHONPATH`/the env points. Print that commit and compare with `origin/main` before a run.
6. **Search before building:** `capabilities_search("<word>")` / `lazytools-code-bridge capabilities <word>`, and `docs/CAPABILITIES.md`. Most "missing" features exist.

## 1. Orient on the official board (first action of every work block)

- `projects_list(owner="all")` -> open projects; pick those with a deadline in the next 7 days and the one the owner named official.
- `projects_schedule(P)` -> tasks with `task_index`, exact `text`, status, dates (the only read with task indexes). `projects_board_summary(P)` -> one-line counts. `projects_gantt(owner="all")` -> paste `text` as is, attach `html_path`; never redraw it.
- Map the work you are about to do to an official task, or add one (step 3) **before** launching any job.
- **Development goes through the system.** Code changes are board tasks run by the dispatcher (cloud for repo-only work); you plan, review and land. Hand edits only for trivial fixes. One board: the official one; trial results are written back the same day (lessons 44-45).
- **Read stored fields, not titles.** Many Gantt items are titles only (no repo, checks, placement): the dry run still lists them `ready`. Before dispatching a project, read every open task's stored fields (section 2 step 5); complete the runnable ones and `hold=True` the rest (lesson 46).

## 2. Plan a new project

Method (SPEC, numbered requirements, contracts, DAG, plan review): follow the `project-start` skill; do not improvise it. Then:

1. `projects_create(project_id, title, objective, owner="claude"|"ceo"|"shared", engine_preference=["codex"], fallback="wait")` -> **draft** (runs nothing).
2. Write each task as a dict. Required: `text` (the brief), `acceptance_criteria` (observable, able to fail). For dispatching also set:
   `task_id` (stable, `[A-Za-z0-9_.-]`), `title` (short; becomes the PR title), `repo` (`owner/name`), `dependency_ids` (task ids), `touches` (repo-relative paths/globs with `/`), `checks` (commands the dispatcher runs in the task checkout; rules below), `tier` (`basic|writing|thinking|critical`), `requested_profile` (`edit-and-run` for writers), `requested_placement` (`local|cloud|auto`), `requested_network` (bool), optional `engine_preference`, `fallback`, `max_check_retries`.
   Unknown or misspelled keys (`depends_on`, `check`) are **dropped silently**. Every writer task needs at least one check that fails before the work: a dispatched task without `checks` becomes `done` on any new commit. A check is one executable plus arguments: it is split into argv and run with `shell=False` (no pipes, redirections, `&&`, `;`), in the task checkout, with the dispatcher's environment plus `PYTHONPATH=src`, a 15-minute timeout, and must not modify tracked files. Prefer `python -m pytest tests/x.py` with the dispatcher started from the right environment; machine paths make the plan non-portable. Checks run under the dispatcher's account outside the worker's approval gate: review what they execute.
3. `projects_review_plan(P, observable_result, deadline, subtasks)`; fix every finding; read `warnings` (touches overlaps). `deadline` needs an explicit UTC offset (`2026-12-05T18:00-08:00`); dates without time are refused.
4. Only when the review returned `ok: true` and `recorded: true`: `projects_promote(...)` with **byte-identical** arguments (digest match). Any change to the subtasks means review again.
5. Confirm what was stored, especially `checks` (a misspelled `check` key leaves the task with none, and neither the doctor nor `--dry-run` would notice): use MCP `projects_get_task(P, task_id)` for each task, or Python `lazybridge.Store(db=PROJECTS_DB).read("blackboard:project:" + P)["tasks"]`; `dispatch --project P --dry-run` shows the launch order; `doctor` flags missing dependencies and check paths.
6. Date the tasks: `projects_schedule_task(P, task_index, expected_text, reason, planned_start_at=..., due_at=..., hold=False)` (full exact text from `projects_schedule`). Every call **replaces** both dates and the hold: an omitted date is cleared and an omitted `hold` resets to `False`, so resend all three each time. Dates are planning only; `hold=True` is what keeps the dispatcher from starting a task. Project deadline later: `projects_set_deadline`. Date a task while it is open: a done task can no longer be dated.

Brief rules (each task `text`): goal, context paths, required behaviour, tests to run, "commit per step, do not push", repository rules. Cloud briefs must not contain local paths (the cloud preflight refuses them, even inside an example). Briefs that touch dependency versions state the supported range (e.g. mcp 1.x and 2.x) and forbid a new mandatory major. Checks: run each check on the base first, it must fail only for what the task fixes (name exact test ids when a file has other failures); real test paths that exist (or that the brief says to create), targeted rather than the whole slow suite, but covering the whole module the task changes (not only the touched test file). Check syntax that works: no `-p` options (the doctor reads the value as a path), Windows paths with forward slashes, Node via `"C:/Program Files/nodejs/npm.cmd" --prefix frontend test` (no `cd`, no bare `npm`). Cloud tasks: `requested_network` must equal the repo's Codex Cloud environment (run `cloud-preflight probe --repo PATH` once per repo; LazyTools and LazyStudio have network on).

## 3. Change the plan while it runs

- Add work: `projects_revise_plan(P, reason, new_tasks, keep=[EVERY non-terminal index: todo AND claimed])`. An index missing from `keep` is **retired** (a claimed one makes the call fail). Retired `task_id`s can never be reused: a re-add needs a new id (`-2`). Two agents must never revise the same project at the same time.
- Neither `revise_plan` nor `edit_task` runs the intake review: apply the section 2 rules yourself (checks present and failing first, criteria able to fail).
- Edit an unclaimed `todo` task in place (text, title, checks, acceptance_criteria, tier, dependency_ids, touches, engine_preference): `projects_edit_task(P, task_id, expected_revision, changes, reason)`. `expected_revision` is the task's stored `revision` (tasks get one when added, so `"0"` usually fails `stale`): read it with `projects_get_task(P, task_id)` in MCP or from the stored task (Python `t.data["revision"]`), else use the revision the last edit returned. Never pass `projects_schedule(...).revision` (a fingerprint of the whole schedule). `repo`, `requested_placement`, `requested_profile` and `requested_network` are **not editable**: get them right before adding, or retire and re-add under a new id.
- Work that reached main another way (landed by hand after a false failure): `projects_mark_landed(P, task_id, pr_url, merge_commit, reason)` (task failed/todo and unclaimed; full 40-char merge sha; PR must be merged into the default branch). Dependants unblock.
- Full profile only: `projects_retire_task`, `projects_reopen_task` (failed/retired -> todo, bounded), `projects_pause` / `projects_resume` / `projects_close`.
- To halt a project: `dispatch_stop(P)`, wait for `dispatch_status(P).running == false`, then `projects_pause`. Pause stops new claims **and** settlement: submitted jobs keep running, and their results are reconciled only after `projects_resume` and a dispatcher restart.
- Task ids: `dispatch_status` returns qualified ids `P/task_id`; `projects_edit_task` and `projects_mark_landed` take the bare `task_id`. Keep your plan's ids. A retry can change a task's revision even if you never edited it: after `stale`, read the current revision with `projects_get_task(P, task_id)` in MCP, or the Python board read (section 2 step 5).

## 4. Dispatch

1. **Doctor first** (CLI only today): `lazytools-code-bridge doctor --project P --repo-root OWNER/REPO=PATH [--land] --json`, under the same environment and the same `--registry-db` (or none) the dispatcher will use; to rehearse an MCP start, run it without the flag under the server's environment. Fix every `error` (repo root detached or without origin, cloud env unmapped, engine CLI missing, check paths missing, stores, approver credential and cards, `gh auth` for `--land`). `dispatch` re-runs it and exits 2 on errors. Never use `--skip-doctor` for a real run; a finding that looks wrong is a defect to report and fix, and if you ever skip, say so and why. The doctor does not catch: a Codex `[concurrency]` limit below `--parallel`, contract or `review_of` tasks (they fail at dispatch), a paused project.
2. Start:
   - MCP: `dispatch_start(project=P, repo_roots={"owner/repo": "PATH"}, worktree_root="DIR", land=True)` -> detached supervised dispatcher, returns `pid`, `log_path`; refused when one already owns the project.
   - Launch mode: until release checks exist (C4/C5), pass `--launch-mode legacy`; the default resolves to governed and refuses local launches, including the local repair of a cloud task (lesson 59).
   - CLI: `lazytools-code-bridge dispatch --project P --supervise --json [--land] [--repo-root SLUG=PATH] [--worktree-root DIR] [--parallel N] [--knowledge-db PATH]`. Rehearse with `--dry-run` (launch order, claims nothing); `--once` is a real pass that can launch jobs.
3. Placement: `local` uses a machine slot (Codex default limit 1: set `[concurrency] codex = N` in `code-bridge.toml` to match `--parallel`, or the router falls back to Claude); `cloud` needs the repo mapped to a cloud environment and a base branch that exists on origin (repo root on a branch, not detached); `auto` = local when a slot is free, else cloud (the default when a task sets nothing and has the default profile). Cloud jobs run outside cards and tickets: the only gate is the review at landing. A dispatched cloud task always runs with `--open-pr --land` (it opens a PR even when the dispatcher was started without `land`) and starts from the mapped checkout's current branch, **without** its dependencies' unmerged commits: release a cloud task only after the code it needs is on that branch on origin. Use `requested_placement="local"` for tasks whose commands you need to see as tickets or that build on unmerged dependency work.
3b. **Cloud polling budget** (until H5 and F119 land): at most one or two dispatchers with cloud work, no extra cloud pollers. If you see `cloud status failed after 5 attempts ... get_task_details` or `waiting for the quota window [budget]` while `route --tier writing` shows quota within limits, the provider is rate-limiting and the dispatcher is resubmitting duplicates: stop the dispatchers and follow the recovery in lessons 51-52 (resync the newest job per task, `cloud-sync --manual`, `cloud-stop` duplicates, hold tasks that already have a PR). Do not merge into a repo's default branch while its cloud tasks are running: their landing will refuse the moved base (lesson 53).
4. Stop: `dispatch_stop(P)` (graceful; running jobs are adopted by the next start). It may return `running: true, stop_requested: true` while shutdown is pending: confirm with `dispatch_status(P)` (`running: false`) before restarting. CLI: Ctrl+C or SIGTERM of the foreground dispatcher.
5. **Tasks with an opened contract and review tasks (`review_of`) are refused by dispatch v1** (`failed ... review/contract tasks not supported`). Dispatch writer tasks with `checks`; open contracts only for tasks you delegate by hand (step 8), and in a project with a running dispatcher first set `projects_schedule_task(..., hold=True)` on that task, or the dispatcher claims it and marks it failed.

## 5. Follow events (two reads, never one waiter per job)

Job events and dispatcher events are separate streams:
- **Job events** (all jobs in the bridge store, every project; filter by `job_id` / `task_id`): MCP loop `bridge_events(cursor, timeout_s=60)` passing back the returned cursor (never loop with the default `timeout_s=0`: busy poll). Kinds: `approval`, `done`, `failed`, `interrupted`, `cancelled`, `landed`. CLI: `lazytools-code-bridge wait-any --all-active --loop --follow --json` (also jobs started later). Not identical: `wait-any`/`wait` also **finish** cloud jobs (land them, push, open PRs, post cloud reviews) while `bridge_events` only reads state. A standalone MCP cloud job is finished by `bridge_apply(job, land=True)` or by someone running `wait JOB` / `cloud-sync`; jobs launched by the dispatcher are finished by the dispatcher.
- **Dispatcher events** (`waiting`, `retry`, `published`, `landed`, `land-failed`, `failed`, `blocked`, ...): never in `bridge_events`. MCP: `dispatch_status(P)` (board by status, running jobs, the project's pending tickets, owner, last events) after each job `done`/`failed` and every few minutes. CLI: the dispatcher's `--json` stdout / its log.
- React only to actionable events: `approval` (decide), `failed`/`land-failed`/`blocked` (diagnose), `landed` (review the PR). Do not narrate launches.
- A job waiting on a ticket is not stale. An unanswered ticket expires as a rejection (TTL, default about 4 h).

## 6. Decide tickets (you are the CEO, the owner is above you)

`bridge_pending()` / `lazytools-code-bridge pending --json` -> read the authoritative `command` and `reason`, not the gist.
- Approve: `bridge_approve(ticket, reason)` = `approve TICKET --ceo --reason ...`. The tool itself refuses with "owner decision required" unless the owner's autonomy policy delegates that class to the CEO in the current mode. Never try another route around a refusal; tell the owner. **A tool success is not authority**: with preset `solo-dev` in `total` mode the tool would accept pushes to the default branch, production tasks, deletes and merges; you still reject the list below.
- Reject: `bridge_reject(ticket, reason)` (always allowed). Give a reason the agent can act on ("stage explicit paths instead of -A").
- Cancel a job: `bridge_cancel(job, reason)` (always allowed; stops the process tree, keeps workspace evidence, rejects its tickets).
- **Always reject, and tell the owner:** history rewrites of pushed commits, force push, push to the default branch, merges, deletes outside the job checkout, anything touching production (scheduled tasks, live DBs, runtime folders), package installs into shared envs, payments or external posts (PR/issue comments count). Details: `references/tickets-and-autonomy.md`.

## 7. Land (lead/CEO only, never the worker)

For each PR the dispatcher (or a cloud job) opened:
1. All CI checks green on the current head (`gh pr checks N`); "no checks reported" is not a pass. Repos without CI: full suite locally plus an independent review, both written on the PR.
2. Read **every** comment, every page: conversation, reviews and inline (`gh api --paginate repos/O/R/pulls/N/comments`, `.../issues/N/comments`, `.../pulls/N/reviews`), including bot findings; for each say fixed / still applies / not applicable. Never truncate the output.
3. Independent review of the final head by a fresh agent that did not write it (opposite engine by default; record the independence level otherwise). Max 3 fix rounds; after that only severe findings block, the rest become follow-up issues.
4. Merge in its own command, never chained after the listing, against the reviewed head SHA; use the repository's merge gate if it has one. The orchestration server has no merge or tag tool: merging, checking main CI and tagging are `gh`/git operations on both paths. You never merge to production runtimes.
5. Tools: `pr_watch_poll(["owner/repo#N"])` / `lazytools-code-bridge watch owner/repo#N --json` for PR events; `pr_navigate` / `navigate` for an automated review-fix loop; `bridge_apply(job, land)` / `apply JOB --land` for a finished cloud job.

## 8. Close tasks

- Dispatcher tasks close themselves: `done` after the job's commit passes every `checks` command (cloud: after landing and checks on the pushed commit). `done` means "checks passed on the branch", not reviewed or merged; local dependants start from that accepted commit. A local task stays `done` even after `land-failed`: push the retained branch and open the PR yourself, then verify it. A PR that fails review becomes a follow-up task. Report delivery only after PR merged and main CI green.
- Hand-delegated important tasks (production, release, consumer-facing, risk medium/high): open a contract **before** delegating: `projects_open_contract(P, task_index, repo, observable_result, acceptance_criteria, required_checks, risk, allowed_effects, requires_review=True)`. Run each required check once and confirm it FAILS before the work. Close with evidence: `projects_close_task(P, task_index, checks=[{"command": ..., "passed": true, "detail": ...}], reason, reviewer, review, review_by, worker)` = `lazytools-projects close-task P IDX --check "CMD=pass" --review ... --review-by ... --reviewer ... --reason ... [--worker W]` (`--worker` required when the task is unclaimed). Every required check by its exact command string; worker, review_by and reviewer must all differ.
- Verification path (full profile): `projects_get_verification(job_id)` -> `projects_accept_verification(job_id, reviewer, reason)` -> `projects_close_accepted_task(P, idx, verification_id)`; or `projects_request_rework` / `projects_block_verification` (human decision).
- A task with no contract: `projects_complete_todo(P, idx, summary)` only after checking in person, summary citing the evidence (PR, commit, tag). Never use it on a contract task.
- Then `projects_add_note(P, text)` for partial progress and show the Gantt.

## 9. Releases

A release is a lead/owner action, never a worker's: version bump + CHANGELOG PR -> green checks + every comment read -> merge -> main green -> tag from that main commit as its own command. A base library (LazyBridge) is tested against its dependents first (downstream suite green) before its tag. Production moves only with the owner's go-ahead in an idle window.

## 10. Authority at a glance

| You (CEO / department head) may | Owner only |
|---|---|
| create/plan/promote/revise/schedule projects; edit and mark-landed tasks | change autonomy mode/preset, issue cards, approver credential |
| start/stop the dispatcher; submit/cancel jobs | approve classes not delegated (refused by the tool) |
| approve delegated ticket classes, except the always-reject list of section 6 even when the tool would accept; reject anything | push to default branch, history rewrite, production, payments/external posts |
| review, land PRs per section 7 | production deploys, releases to production runtimes |
| close tasks with evidence (never your own work as reviewer) | waive a required review |

## 11. Rules that bite

- Never `git add -A`/`git add .`; stage explicit paths and grep the diff for private ids, tokens and machine paths.
- English in repos; plain commit messages, no AI attribution.
- A config file a script owns is changed in that script, never by hand.
- Fix the root, no monkeypatching; real defects first, residual theoretical risk in one line.
- Sub-agents you delegate to get a self-contained brief (goal, where things are, deliverable, rules, this skill); never two agents on the same files; you verify before merging.


> ## Setup on a new host (once)
  
  1. Python 3.11+, a dedicated environment: `pip install "lazytoolkit[mcp,engines] @ git+https://github.com/selvaz/LazyTools.git@<release tag>"`; the `codex` and/or `claude` CLIs logged in; `gh auth login` for landing.
  2. Choose absolute paths for the projects store and the bridge job store; set `LAZYTOOLS_PROJECTS_STORE_DB` and `LAZYTOOLS_CODE_BRIDGE_DB` identically for the MCP server and every shell. Set `LAZYTOOLS_CODE_ROOT` to the folder that holds your checkouts and `LAZYTOOLS_PROJECTS_TOOLS=full` for verification tools.
  3. Register the MCP server in your client as a stdio server: `lazytools-orchestration-mcp --allow-unsafe` (same environment as the CLI). Check with `lazytools-orchestration-mcp --allow-unsafe --list-tools`.
  4. The owner (never the agent) initializes the approval registry the dispatcher will use and sets the autonomy: `lazytools-code-bridge approver-credential init` then `lazytools-code-bridge approver-credential autonomy --mode supervised --preset with-production` (add the same `--registry-db` the dispatcher will use, or none for an MCP-started dispatcher).
  5. Optional: `code-bridge.toml` (`LAZYTOOLS_CODE_BRIDGE_CONFIG`): `[concurrency] codex = N` to match `--parallel`; cloud environments per repository (`lazytools-code-bridge setup-skill` installs the cloud setup guide).
  6. Check: `lazytools-code-bridge doctor --project <a test project> --repo-root OWNER/REPO=PATH --json` returns no errors. Run trials on a separate projects store, never on the official one.
  
  Related bundled skill: `agent-operations` (briefs, routing, merge and release checklists). Install this one with `from lazytools.skills.agent_skills import install_agent_skill; install_agent_skill("orchestrator")` (copies `SKILL.md` and `references/`).