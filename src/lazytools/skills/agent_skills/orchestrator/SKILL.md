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

Tool names, signatures, CLI flags, dispatcher behaviour, delegation refusals, store forwarding, and concurrency defaults below were checked against LazyTools v0.18.3 at commit `adad7fc`, 2026-12-05. Exact signatures: `references/tools-and-commands.md`. MCP <-> CLI/Python map: `references/equivalence.md`. Tickets, classes, presets: `references/tickets-and-autonomy.md`. History of incidents: `references/lessons.md`. Review record: `references/review-2026-11-28.md`. When this file and `--help` disagree, `--help` wins; report the difference.

## 0. Setup check (once per session, 2 minutes)

1. **Same four stores everywhere.** Use absolute paths, identical in the MCP server environment and every shell (the dispatcher is a detached child process): projects store `LAZYTOOLS_PROJECTS_STORE_DB`; bridge jobs `LAZYTOOLS_CODE_BRIDGE_DB` (or `--db`); approval registry `LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB`; and optional knowledge store `LAZYTOOLS_KNOWLEDGE_DB`. **Registry resolution:** `--registry-db`, else env `LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB`, else `<stem>.registry.sqlite` beside an explicit `--db` **flag** (the env var `LAZYTOOLS_CODE_BRIDGE_DB` does not trigger it), else the projects store. MCP tools read the registry env var too and `dispatch_start` passes all four store variables to the dispatcher, so set the same registry env var for the server and the shell, and the owner's cards and autonomy preset must be provisioned in that registry. Wrong registry symptom: doctor errors `coder-hand-missing`, `autonomy-preset-missing`, `approver-credential-missing`. Without `--registry-db`, `approve`/`reject` also search the registry recorded on each job.
2. **MCP server on a real file store?** An empty `projects_list(owner="all")` proves nothing (empty store or the in-memory fallback, which `dispatch_start` refuses). Check a project you know with `projects_get(ID)`.
3. **Which board will you write to?** You cannot read the MCP server's environment. If the project list shows the official projects and you are running a trial, stop: trials never run on the official store.
4. **Which tools do you have?** Writers (`dispatch_start`, `dispatch_stop`, `projects_create`, `bridge_approve`, ...) need the server started with `--allow-unsafe`; with `projects_task_principal` in its `--config` only `projects_edit_task` / `projects_mark_landed` remain of the projects writers. Default profile `core`; `LAZYTOOLS_PROJECTS_TOOLS=full` adds `projects_notes`, pause/resume/close, retire/reopen/reopen_done, find/get_contract, `projects_repos_for_project`, verification tools, `projects_set_brake_enabled`. `lazytools-orchestration-mcp --allow-unsafe --list-tools` prints what you get. Plan around it.
5. **Code is current.** The dispatcher and jobs import LazyTools from `PYTHONPATH`/the env. Print that commit and compare with `origin/main` before a run; launch fix jobs from current main, not an old worktree (a stale bridge lost queued launches, lesson 79).
6. **Search before building:** `capabilities_search("<word>")` / `lazytools-code-bridge capabilities <word>` and `docs/CAPABILITIES.md`. Most "missing" features exist.

## 1. Orient on the official board (first action of every work block)

- `projects_list(owner="all")` -> open projects; pick those with a deadline in the next 7 days and the one the owner named official.
- `projects_schedule(P)` -> tasks with `task_index`, exact `text`, status, dates (the only read with indexes). `projects_board_summary(P)` -> one-line counts. `projects_gantt(owner="all")` -> paste `text` as is, attach `html_path`; never redraw it.
- Map the work to an official task, or add one (section 3) **before** launching any job.
- **Development goes through the system.** Code changes are board tasks run by the dispatcher (cloud for repo-only work); you plan, review and land. Hand edits only for trivial fixes. Writer work runs only through the bridge (`lazytools-code-bridge run`, `quick`) or the dispatcher; read-only reviews are exempt. One board: the official one; trial results are written back the same day.
- **Read stored fields, not titles.** Many Gantt items are titles only: the dry run lists them `ready`. Before dispatching, use MCP `projects_get_task` to read every open task with `projects_get_task(P, task_id)` (fields: `revision, status, checks, dependency_ids, touches, repo, requested_placement, requested_profile, requested_network, tier, title, text, acceptance_criteria`); complete the runnable ones and `hold=True` the rest.

## 2. Plan a new project

Method (SPEC, numbered requirements, contracts, DAG, plan review): follow the `project-start` skill. Then:

1. `projects_create(project_id, title, objective, owner="claude"|"ceo"|"shared", engine_preference=["codex"], fallback="wait")` -> **draft** (runs nothing).
2. Write each task as a dict. Required: `text` (the brief), `acceptance_criteria` (observable, able to fail). For dispatching also set: `task_id` (`[A-Za-z0-9_][A-Za-z0-9_.-]*`), `title` (becomes the PR title), `repo` (`owner/name`), `dependency_ids`, `touches` (repo-relative paths/globs with `/`), `checks`, `tier` (`basic|writing|thinking|critical`), `requested_profile` (`edit-and-run` for writers), `requested_placement` (`local|cloud|auto`), `requested_network` (bool), optional `engine_preference`, `fallback`, `max_check_retries` (default 2), `check_timeout_s` (int 60-7200, default 900).
   Unknown or misspelled keys (`depends_on`, `check`) are **dropped silently**. Every writer task needs at least one check that fails before the work: a task without `checks` becomes `done` on any new commit. A check is one executable plus arguments, split to argv and run with `shell=False` (no pipes, redirections, `&&`, `;`) in the task checkout with the dispatcher's environment plus `PYTHONPATH=src`; it must not modify tracked files. A check that times out is retried once after 30 s; a repeated timeout fails the task `check-timeout` without a repair job. Checks run under the dispatcher's account outside the worker's approval gate: review what they execute.
3. `projects_review_plan(P, observable_result, deadline, subtasks)`; fix every finding; read `warnings` (touches overlaps). `deadline` needs an explicit UTC offset (`2026-12-05T18:00-08:00`); date-only is refused.
4. Only when the review returned `ok: true` and `recorded: true`: `projects_promote(...)` with **byte-identical** arguments (digest match). Any change to the subtasks means review again.
5. Confirm what was stored before dispatch with `projects_get_task(P, task_id)` per task (a misspelled `check` key leaves no checks and neither doctor nor `--dry-run` notices). From the CLI or Python, read `t.data[...]` or read the stored tasks with `lazybridge.Store(db=PROJECTS_DB).read("blackboard:project:" + P)["tasks"]`. `dispatch --project P --dry-run` shows the launch order and reports incomplete open tasks without blocking ready ones.
6. Date the tasks: `projects_schedule_task(P, task_index, expected_text, reason, planned_start_at=..., due_at=..., hold=False)` (full exact text from `projects_schedule`). Every call **replaces** both dates and the hold: resend all three each time. `hold=True` is what keeps the dispatcher from starting a task; dates are planning only. Only open (`todo`/`claimed`) tasks can be dated. Project deadline later: `projects_set_deadline(P, target_completion_at)`.

Brief rules (each task `text`): goal, context paths, required behaviour, tests to run, "commit per step, do not push", repository rules, "edit files with the edit tool; run `git add <explicit paths>` and `git commit` as separate plain commands (a shell wrapper or here-string edit becomes an owner-only `unknown` ticket)", "put test scratch under the system temp dir; deleting untracked paths inside the checkout may be `checkout_local`, while deleting tracked worktree files is `delete_files` and owner-only", "use Python at <exact path> (`python -m pytest` with that interpreter)": the default interpreter may lack pytest, and a worker can stop when it cannot run tests; for Claude workers also "one plain command per call: no `;`, `&&`, pipes or `git -C`; read and list files with the Read/Glob tools" (compound reads become owner-only tickets). Cloud briefs must not contain local paths (even in an example). Briefs touching dependency versions state the supported range and forbid a new mandatory major. For changelogs or release notes, generate the authoritative PR list into a file first and tell the job to use only that file.
Checks: run each on the base first; it must fail only for what the task fixes (name exact test ids when a file has other failures); real paths that exist (or that the brief creates); targeted, but covering the whole module the task changes. No `-p` options, Windows paths with forward slashes, invoke the installed `npm.cmd` directly with `--prefix frontend test`. A held task is still checked by doctor: give a follow-up task checks on files that exist on main, or add it only after its base PR merges. Cloud tasks: `requested_network` must equal the repo's Codex Cloud environment (`cloud-preflight probe --repo PATH` once per repo); a repo with neither a mapped Codex cloud environment (`cloud-envs`) nor a Claude routine (`[cloud.claude.routines]`) has no cloud path (unattended Claude cloud needs a routine trigger; creating either is an owner action).

## 3. Change the plan while it runs

- Add work: `projects_revise_plan(P, reason, new_tasks, keep=[EVERY todo, claimed and failed index you want to keep])`. An index missing from `keep` is **retired** (a claimed one makes the call fail; failed ones are retired too). Retired `task_id`s can never be reused: re-add with a new id (`-2`). Never two agents revising the same project at once. Before calling a task stuck, read its `cancel_disposition` and look for a `-2` replacement.
- Neither `revise_plan` nor `edit_task` runs the intake review: apply the section 2 rules yourself (checks present and failing first, criteria able to fail).
- **Edit** an unclaimed `todo` task in place: `projects_edit_task(P, task_id, expected_revision, changes, reason)`. Editable keys: `text, title, checks, acceptance_criteria, tier, dependency_ids, touches, engine_preference, repo, requested_placement, requested_profile, requested_network, check_timeout_s` (no null values; `repo` cannot change once dispatched). `expected_revision` = the `revision` field of `projects_get_task(P, task_id)`; each edit returns the new one. A retry can change it without your edit: after `stale`, re-read. Never pass `projects_schedule(...).revision`. Returns `{"ok": false, "error": {"code": stale|conflict|invalid|forbidden|unavailable}}` on refusal.
- **Retire / reopen** (full profile): `projects_retire_task(P, task_index, expected_text, reason, disposition)` with disposition `obsolete|superseded|wrong_plan` (`superseded` also needs `superseded_by_task_index`); only todo/claimed/failed, never finished work. `projects_reopen_task(P, task_index, expected_text, reason)` puts a `failed` or retired (`cancelled`) task back to `todo`: reason at least 30 characters saying what is different, and at most 2 reopens per index. `projects_reopen_done_task(..., owner, reason)` only when a closing verification was vacuous.
- **Work that reached main another way:** `projects_mark_landed(P, task_id, pr_url, merge_commit, reason)`: task `failed`, `todo` or `cancelled` (not a retired one with a disposition) and unclaimed, or a claim whose lease expired or whose job was cancelled; `repo` set; full 40-hex merge sha; PR merged into the default branch at that commit (checked with `gh`). It marks the task `done` and reopens dependants that were blocked by it.
- To halt a project: `dispatch_stop(P)` (CLI `dispatch-stop --project P`), wait for `dispatch_status(P).running == false`, then (full) `projects_pause`. Pause stops new claims **and** settlement: submitted jobs keep running and are reconciled only after `projects_resume` and a dispatcher restart.
- Ids: `dispatch_status` returns qualified `P/task_id`; edit/mark_landed/get_task take the bare `task_id`. After `stale`, read the current revision with `projects_get_task(P, task_id)` in MCP, or the Python board read (section 2 step 5). A retry can change the revision.

## 4. Dispatch

1. **Doctor first**, under the same environment and registry the dispatcher will use: MCP `dispatch_doctor(project, repo_roots?, land?, cwd?, worktree_root?)` -> `{ok, findings}`; CLI `lazytools-code-bridge doctor --project P --repo-root OWNER/REPO=PATH [--land] --json`. Fix every `error` (repo root detached or without origin, cloud env unmapped, engine CLI missing, check paths missing, stores, approver credential and cards, `gh auth` for `--land`, governed-launch evidence). Findings for held tasks are warnings. `dispatch` re-runs doctor and exits 2 on errors. Never `--skip-doctor` on a real run. Doctor does not catch: a Codex `[concurrency]` limit below `--parallel`, contract or `review_of` tasks (they fail at dispatch), a paused project.
2. Start:
   - MCP: `dispatch_start(project=P, repo_roots={"owner/repo": "PATH"}, worktree_root="DIR", land=True, cwd=None)` -> detached supervised dispatcher, returns `pid`, `log_path`; `{"ok": false, "error": "dispatcher already running"}` if one owns the project. It has no `--parallel/--once/--dry-run/--knowledge-db`.
   - **Auto review (main >= 61f7829, #530, opt-in):** `dispatch_start(..., auto_review=True)` / `dispatch --auto-review`: after a task's checks pass and its PR is open, the dispatcher asks the opposite engine for an independent review of the PR range (merge-base of the freshly fetched target and the head), posts the `independent-review v1` comment, and on a blocking verdict queues a bounded repair pinned to the author engine, then re-reviews. Authors = engines of every attempt that left commits; two engines -> no verdict, `review-unavailable` ("mixed authorship"), the lead decides. Reviewer missing/quota/auth/timeout (45 min) -> `review-unavailable`, never a same-engine fallback. Events: `reviewed`, `review-blocked`, `review-unavailable`. The review runs synchronously inside the dispatcher pass. You still read the verdict and merge.
   - **Auto merge (main >= 624d9f3, #536, opt-in):** `dispatch_start(..., auto_merge=True)` / `dispatch --auto-merge` merges a PR only when ALL hold: the dispatcher's own in-process review verdict is no-blocking for the exact current head, every CI check on that head is green (none reported = not green), and a live OWNER merge card matches (class `merge`, tier sensitive, scope digest over repo, base, max changed lines, forbidden paths, gate; re-validated right before `gh pr merge --match-head-commit`). Anything missing -> `merge-held` with the reason. Issuing the card (`approver-credential issue-merge-card`) is an owner action; without a card the flag only produces `merge-held` events.
   - CLI: `lazytools-code-bridge dispatch --project P --supervise --json [--land] [--repo-root SLUG=PATH] [--worktree-root DIR] [--parallel N] [--knowledge-db PATH] [--launch-mode legacy] [--registry-db DB]`. `--dry-run` claims nothing; `--once` is a real pass that can launch jobs.
   - **Launch mode:** dispatcher launches carry a task claim and need `--launch-mode legacy` until release evidence exists; otherwise doctor reports `governed-launch-unavailable` and the local repair of a cloud task is refused. MCP `dispatch_start` gets that setting from the server config key `dispatch_launch_mode`. `delegate` chooses its own launch mode and has no `--launch-mode` option.
   - **Delegate refusals:** `delegate` refuses strict + cloud; read-only or review profiles in cloud; a cloud job without an explicit engine or with model/effort/tier; any pipeline with model/effort/tier; and a cloud pipeline writer other than Codex. MCP also refuses `where=auto|cloud` without `allow_cloud=true` and refuses scoped tasks. The default pipeline works only for the `selvaz/LazyTools` origin and requires `LAZYTOOLS_PIPELINE_GATE` to name an existing file.
3. **Placement:** `local` uses a machine slot (Codex default limit 1: set `[concurrency] codex = N` in `code-bridge.toml` to match `--parallel`, or the router falls back to Claude); `cloud` needs the repo mapped to a cloud environment and a base branch that exists on origin (repo root on a branch, not detached); `auto` = local when a slot is free, else cloud (the default when a task sets nothing and has the default profile). Cloud jobs run outside cards and tickets: the only gate is review at landing. A dispatched cloud task always runs with `--open-pr --land` and starts from the mapped checkout's current branch **without** its dependencies' unmerged commits: release a cloud task only after the code it needs is on that branch on origin. Use `requested_placement="local"` for tasks whose commands you need to see as tickets or that build on unmerged work. A cloud task is not retried; if the base moved before landing, the dispatcher retries the landing once with the diff applied on the new base (events `rebase-landed` / `rebase-land-failed`); on `rebase-land-failed` run `apply JOB --land --rebase-ok` yourself or reopen the task. Do not merge into a repo's default branch while its cloud tasks run.
4. **Cloud trouble:** at most one or two dispatchers with cloud work, no extra pollers. `cloud status failed after 5 attempts` or `waiting for the quota window` while `route --tier writing` shows room means the provider rate-limits: stop the dispatchers, then recover with MCP `bridge_resync(job_id, reason)` / CLI `resync JOB` (a job failed by a poll error though the provider finished) and `bridge_cloud_sync()` / `cloud-sync --manual` (reconcile and land every live cloud job); `cloud-stop` stops duplicate provider tasks; `hold=True` tasks that already have a PR.
5. **Stop:** only with `dispatch_stop(P)` / `dispatch-stop --project P`, never by killing the process (a hard kill mid-checkout left a half-made clone whose empty tree was later committed as deletions). It is graceful; running jobs are adopted by the next start). `running: true, stop_requested: true` means shutdown is pending: confirm with `dispatch_status(P)` (`running: false`) before restarting. **Stopping work on a task whose PR is already merged:** `dispatch-stop` first, then `cancel JOB --final`, then `hold=True`, then `projects_mark_landed`.
6. **Contract and `review_of` tasks are refused by dispatch** (`failed ... review/contract tasks not supported`). Open contracts only for tasks you delegate by hand (section 8), and in a project with a running dispatcher first set `hold=True` on that task.
7. **Cancel:** `bridge_cancel(job, reason, final=False)` / `cancel JOB --reason R [--final]`. A plain cancel of a dispatcher job is retried once with its preserved commit; `--final` / `final=true` fails the task without retry (use this to really stop it). An unclaimed cancelled task can be `mark_landed`.

Claude auth: when Claude's CLI login has expired, telemetry reports `claude_auth_expired`, `route` prints `claude excluded: claude_auth_expired`, and doctor raises `claude-auth-expired` (#521). The fix is an owner action (`claude`, then `/login`).

## 4a. Writer defaults (LazyTools 0.18+)

- **Auto mode + cards** is the default local writer mode (since 0.18.0): routine edits and commands run on the owner's delegated cards, sensitive requests still become tickets. `run --strict` selects the previous local writer profile and refuses any local or cloud launch whose brief check has errors; it does not change cloud approvals. `delegate` instead refuses `mode=strict` with cloud placement.
- **Explicit model choice:** `--engine` + `--model` + `--effort` (no `--tier`) bypass the quota router. With `--tier`, explicit `--model` / `--effort` override the router's pick and the override is recorded in the job's routing record (`routing.override`). `--effort` and `--needs` are not accepted for cloud jobs.
- **Ask the minimum:** every writer job (local, cloud, dispatcher) automatically starts with the shared preamble (`docs/code-bridge.md`, "Writer preamble"): decide routine choices, record assumptions in the report, stop only for owner-only matters, and then ask once with a proposed default per question. Read-only, review and cloud-review jobs do not get it. Do not paste it into briefs.

## 4b. Speed path for small low-risk changes (`quick`, LazyTools >= main after #519)

Use it for one repo, a small change, low risk (a pin, a doc line, a small fix with a test). Use the full procedure (sections 2-8) for production, releases, multi-task projects and anything touching permissions.

```
lazytools-code-bridge quick --repo-root OWNER/REPO=PATH --task @brief.md --check "CMD" [--check "CMD"] [--tier basic|writing] [--project P] [--json]
```
MCP: `bridge_quick(...)` (same arguments, local only). Flow: records a board task in project P (default `quick-<repo>`), runs the writer in a fresh clone, runs every `--check` (shell=False; one repair attempt with the failing output), requires a new commit and a clean tree, runs a read-only review by the OPPOSITE engine on the exact head it will push (strict single `verdict:` line; stops if no opposite engine), and only with green checks and `no-blocking` pushes and opens the PR with the review as an `independent-review v1` comment. It prints the merge-gate step and never merges: you still run the repository merge gate as its own command.

It waits for a free local slot (#524) and its review covers the full `base..head` diff, with a `base:` line in the comment (#525). Since #526 a stale/unreadable opposite-engine telemetry admits the reviewer with a warning (exhausted, busy, missing or same-engine reviewers are still refused) and quick leads its error with the real job error. Remaining gaps (29/11):
- Cloud placement was removed; quick is local only.
- A `claude_auth_expired` reviewer is admitted with a warning and fails at launch (follow-up). If quick stops after the writer, the commit stays in its clone under %TEMP%/lazytools-quick-worktrees: push it and get an independent review instead of rerunning.

Measured (29/11): request to PR in 5 min 13 s for a small fix with one repair, zero owner tickets.

## 5. Follow events (one monitor per kind of work)

**One monitor specification:** choose the monitor for the kind of work. Every monitor emits a notification for each terminal state and for empty or error output. Apart from those diagnostics, it emits only actionable events and does not narrate launches.

- **Dispatcher project:** when attaching, read `dispatch_status(P)` once because an empty `dispatch_wait` cursor starts at the current end of the log. Then loop on `dispatch_wait(P, timeout_s<=300, cursor)` and always pass the returned cursor into the next call; events are gap-free from that first call onward. The CLI equivalent is `dispatch-wait --project P --timeout S --cursor C --json`. It returns pending tickets and actionable dispatcher events, but excludes `cancelled`; recover cancellations and other state changes with `dispatch_status`. Treat timeout, empty output, and errors as monitor outcomes that must be reported.
- **Standalone jobs:** start one persistent `lazytools-code-bridge wait-any --all-active --loop --follow --json` stream. Do not re-arm it after each event. Re-arm only when it expires, and first run `jobs --all --json` to recover every job state. The stream covers jobs started later and emits every terminal state; report empty or error output. `wait-any`/`wait` also finish cloud jobs, while `bridge_events` only reads them.
- **`delegate` runs:** poll `delegate-status --kind K ID`, or repeat bounded `delegate-wait --kind K ID --timeout 300` calls; after `timed_out`, check `pending` / `bridge_pending`, then repeat the bounded wait. MCP equivalents are `delegate_status(delegate_id, kind)` and `delegate_wait(delegate_id, kind, timeout=300)`. For `kind=pipeline`, poll `pending` / `bridge_pending` regardless of delegate status; the pipeline stays `running` while its local writer awaits approval. Only `kind=job` exposes delegate status `awaiting_approval`. Report every terminal state and empty or error output.
- Actionable events are approvals; failures, interruptions, cancellations, blocks, or landing failures; and successful terminal states such as `done` or `landed` that require verification or review. A job waiting on a ticket is not stale. An unanswered ticket expires as a rejection after 4 hours by default (`LAZYTOOLS_CODE_BRIDGE_TICKET_TTL`).
- Dispatcher status remains available as `dispatch_status(P, last_n=50)` / `dispatch-status --project P [--last N] --json`. Queued `run --wait-for-slot` jobs appear in `jobs` immediately, and a dead waiter becomes `failed`.

## 6. Decide tickets (you are the CEO, the owner is above you)

`bridge_pending()` / `pending --json` -> read the authoritative `command` and `reason`, not the gist.

**Ask the minimum.** Decide the delegated ticket classes yourself; send the owner only the owner-only classes below (credentials or secrets, production systems or data, payments or external posts, pushes to the default branch, merges, force pushes, `delete_files` including tracked worktree deletion, deletes outside the checkout, a self-contradicting brief), in one batched message with a proposed default for each.
- Approve: `bridge_approve(ticket, reason)` = `approve TICKET --ceo --reason ...`. The tool refuses with "owner decision required" unless the owner's policy delegates that class to the CEO in the current mode. Never route around a refusal; tell the owner. **A tool success is not authority**: in `total` mode the tool would accept pushes to the default branch, production tasks, deletes and merges; you still reject the list below.
- Reject: `bridge_reject(ticket, reason)` (always allowed); give a reason the agent can act on ("stage explicit paths instead of -A").
- **Always reject, and tell the owner:** history rewrites of pushed commits, force push, push to the default branch, merges (`gh pr merge`), deletes outside the job checkout, anything touching production (scheduled tasks, live DBs, runtime folders), package installs into shared envs, payments or external posts (`gh pr/issue comment`, `gh issue create`), `git add -A`/`.`, commands you cannot fully read. Class table: `references/tickets-and-autonomy.md`.
- Owner-only in practice: classes `unknown` and `payment_or_external_post` (floor in every preset), and `delete_files` / `push_default_branch` / `production_task` under preset `with-production`; `delete_files` includes tracked worktree deletion and unsafe path cases (tell the owner; do not approve it yourself). Changing the autonomy mode or preset, issuing cards, `approver-credential ...`: owner only.

Class `checkout_local` (#520, LazyTools main): `rm` / `Remove-Item` of untracked paths confined to the job checkout (including directories), `git rm --cached` (including `-r`), and explicit-path `git restore` / `git checkout --` are delegated to the CEO in supervised mode. Paths must stay outside `.git` and cannot cross links or reparse points; deleting tracked worktree files is `delete_files`. Read-only compound lines (every segment read-only; `%` only inside `--format/--pretty/--date` values) get read-only cards.

## 7. Land (lead/CEO only, never the worker)

For each PR the dispatcher or a cloud job opened:
1. All CI checks green on the current head (`gh pr checks N`); "no checks reported" is not a pass. Repos without CI: full suite locally on the reviewed head plus an independent review, both written on the PR; check a failure on origin/main before calling it pre-existing.
2. Read **every** comment, every page: conversation, reviews and inline (`gh api --paginate repos/O/R/pulls/N/comments`, `.../issues/N/comments`, `.../pulls/N/reviews`), including bot findings; each is fixed / still applies / not applicable. Never truncate the output.
3. Independent review of the final head by an agent that did not write it; the reviewer keeps ONE session per PR across all rounds (owner 30/11: it re-checks its own earlier findings first, then the whole diff), never the writer's session (opposite engine by default; record the independence level otherwise). Never skip it for PRs touching permissions, sandbox roots or classifiers. A verdict covers only the head the reviewer read: any later commit (fix, merge of main) needs a fresh review; the lead never writes a verdict for code it changed. A PR older than a merged sibling on the same module gets main merged in (merge commit, `pr-update` / `pr_update(repo, pr)`) before the final review. Max 3 fix rounds; after that only severe findings block.
4. Merge in its own command, never chained after the listing, against the reviewed head SHA; use the repository's merge gate if it has one. The orchestration server has no merge or tag tool: merging, checking main CI and tagging are `gh`/git operations on both paths. Never merge to production runtimes.
5. Merge conflicts: resolve hunk by hunk (`git checkout -m FILE`), never `--ours/--theirs` for a whole file; afterwards `git diff MERGE^2 MERGE -- FILE` must show only the intended hunk.
6. Tools: `pr_watch_poll(["owner/repo#N"], no_ci=False)` (one poll; kinds `head comment inline verdict check review conflict ready merged closed`) / CLI `watch owner/repo#N --json [--no-ci] [--request-review TEXT]` (loop); `pr_navigate(repo, pr, reviewer_cmd, checks, max_rounds)` / `navigate` for an automated review-fix loop; `pr_update(repo, pr)` / `pr-update owner/repo#N` (merge default branch into the PR head; conflicts reported, nothing pushed); `bridge_apply(job, land)` / `apply JOB --land [--rebase-ok]` for a finished cloud job (the MCP tool has no `rebase_ok`).
7. Fix jobs on a PR branch use a **full clone** (`git clone --branch <pr-branch> <origin-url> <dir>`), not `git worktree add`: Codex write jobs refuse a linked worktree. If a job leaves work uncommitted, commit it yourself with explicit paths.

## 8. Close tasks

- Dispatcher tasks close themselves: `done` after the job's commit passes every `checks` command (cloud: after landing and checks on the pushed commit). `done` means "checks passed on the branch", not reviewed or merged; local dependants start from that accepted commit. **On `land-failed`:** a local task stays `done`; push the retained `dispatch/<project>/<task>` branch and open the PR yourself (or restart the dispatcher with `--land`, which finishes pending landings), then verify it; `projects_mark_landed` does not apply to a `done` task. A PR that fails review becomes a follow-up task. Report delivery only after the PR is merged and main CI is green.
- If a `done` job still holds a slot or repository lock, find a live worker whose arguments contain `--job-id JOB_ID` (`Get-CimInstance Win32_Process` on Windows, or `ps -ef` on POSIX) and stop that process tree.
- Hand-delegated important tasks (production, release, consumer-facing, risk medium/high): open a contract **before** delegating: `projects_open_contract(P, task_index, repo, observable_result, acceptance_criteria, required_checks, risk, allowed_effects, requires_review=True)`. Run each required check once and confirm it FAILS before the work. Close with evidence: `projects_close_task(P, task_index, checks=[{"command": ..., "passed": true, "detail": ...}], reason, reviewer, review, review_by, worker)` = `lazytools-projects close-task P IDX --check "CMD=pass" --review ... --review-by ... --reviewer ... --reason ... [--worker W]` (`--worker` required when unclaimed). Every required check by its exact command string; worker, review_by and reviewer must all differ.
- Verification path (full profile): `projects_get_verification(job_id)` -> `projects_accept_verification(job_id, reviewer, reason)` -> `projects_close_accepted_task(P, idx, verification_id)`; or `projects_request_rework` / `projects_block_verification`.
- A task with no contract: `projects_complete_todo(P, idx, summary)` only after checking in person, summary citing the evidence. Never on a contract task.
- Then `projects_add_note(P, text)` for partial progress and show the Gantt.

## 9. Releases

A release is a lead/owner action, never a worker's: version bump + CHANGELOG PR (changelog lines generated from the real merged-PR list) -> green checks + every comment read -> merge -> main green -> tag from that main commit as its own command. A base library (LazyBridge) is tested against its dependents first. Production moves only with the owner's go-ahead in an idle window.

## 10. Authority at a glance

| You (CEO / department head) may | Owner only |
|---|---|
| create/plan/promote/revise/schedule projects; edit, retire, reopen, mark-landed tasks | change autonomy mode/preset, issue cards, approver credential |
| start/stop the dispatcher; submit/cancel jobs | approve classes not delegated (refused by the tool) |
| approve delegated ticket classes, except the always-reject list of section 6; reject anything | push to default branch, history rewrite, production, payments/external posts |
| review, land PRs per section 7 | production deploys, releases to production runtimes |
| close tasks with evidence (never your own work as reviewer) | waive a required review |

## 11. Rules that bite

- Never `git add -A`/`git add .`; stage explicit paths and grep the diff for private ids, tokens and machine paths.
- English in repos; plain commit messages, no AI attribution.
- A config file a script owns is changed in that script, never by hand.
- Fix the root, no monkeypatching; real defects first, residual theoretical risk in one line.
- A failure that also appears on the PR's base is environmental: suspect the machine first (e.g. global git ignore for `error.log`; rerun with `XDG_CONFIG_HOME` on an empty dir). Heavy suites under load can time out checks: run them when the machine is quiet. Briefs that run the code bridge tests set `XDG_CONFIG_HOME` and `LAZYTOOLS_QUOTA_CACHE` to empty temp folders.
- A brief's factual premise is verified in code before dispatching it.
- When Claude quota telemetry is unreadable or everything routes to Codex, run `claude -p "/usage"` first: an expired headless login looks like parser drift. Re-login is an owner action.
- Sub-agents you delegate to get a self-contained brief (goal, where things are, deliverable, rules, this skill); never two agents on the same files; you verify before merging.

## 12. Rules from experience (general; each has its reason)

Delegation and briefs
- Prefer `quick` over a dispatcher task for a one-repo small change. Reason: measured minutes instead of hours, same checks and opposite-engine review.
- Do not tell workers to run the acceptance-check scripts themselves; the dispatcher runs them outside the sandbox. Write checks that need no network or shared checkout. Reason: a sandboxed job that runs them asks for owner tickets.
- Remember that rejecting a ticket fails a dispatcher job ([policy]); for routine work prefer briefs that avoid ticketed commands, and re-run via `quick` if it fails. Reason: each rejection costs a whole attempt.
- Never approve an owner-floor ticket (`unknown`, payments/external posts) yourself, not even citing a broad owner instruction; reject it with an actionable reason. Reason: the floor is the owner's oversight; the permission classifier enforces it.
- Tell writers to edit files with the edit tool and to run `git add` and `git commit` as separate plain commands, never chained in one shell line. Reason: chained lines classify `unknown` and stop the job on an owner ticket.
- Preflight every agent: network need, mapped environment, branch free. Reason: cloud has no data-host network; same-branch jobs collide.
- Keep in flight only what you can verify one by one. Reason: speed without control wastes runs.
- Make the first brief decide every open design question, give Goal / Context / Constraints / Done when / Report, and say "implement now, code and tests committed". Reason: broad briefs make Codex stop at analysis.
- A job that ends with no report or "no diff" is a failure to investigate, never green. Reason: evidence must come back as text you can read.
- Treat Codex/Claude output as input to your own judgement, not as authority. Reason: assistants are not oracles.
- One agent per task, told not to spawn sub-agents unless the brief allows it; never two agents on the same branch or files. Reason: nested work escapes verification.
- Grep every agent's commits, PR bodies and comments for AI attribution or session links and strip them. Reason: briefs alone did not stop them.
- Test data sources with the project's own collectors or Python, not `curl` from a sandboxed shell. Reason: the sandbox blocks hosts.

Failure handling and verification
- A plain local `run` with the default or review profile resolves to bridge-gated under the default `--launch-mode auto`; `--launch-mode legacy` is harmless. Dispatcher claims can still require legacy mode until release evidence exists.
- Never wait unbounded: use the section 5 monitor for the kind of work. Re-arm a standalone stream only on expiry and check `jobs --all --json` first; a dispatcher loop always reuses its cursor. Reason: one-shot ticket watchers and expired monitors lost events.
- Before the first fix, build a fast repro that reports ALL failures and measure where time goes; run the long end-to-end once at the end. Reason: one fix per 50-minute run wastes days.
- Live-test any new orchestration loop end to end and list every duty of the role it takes over (launch, settle, watch tickets). Reason: unit-tested parts hid missing glue.
- A long MCP write call that returns a strange error (`NoneType ... strip`) may still be running: inspect the repo and job before retrying. Reason: duplicate runs corrupt work.
- A timeout wrapping a retry loop bounds the whole loop: size it as attempts x per-attempt budget, rely on the idle timeout for stalls. Reason: one slow attempt exhausts it.
- A script and the library it imports must come from the same checkout (editable install); check from a neutral cwd. Reason: new script plus frozen library dies on ImportError unnoticed.
- Say "CI blocked by billing" only if the run has 0 steps and no log (`gh run view ID --log-failed`). Reason: a red job once passed as billing.
- Fix lint/test findings even when already on main. Reason: "pre-existing" is not an exemption.
- A rule that matters needs a gate in code; if it exists only as text, add the gate or say it is unenforced. Reason: written rules were skipped.
- When you need a tool or MCP function that does not exist, add it to the product; do not bypass it with library calls. Reason: bypasses leave no record.

Merging and releasing
- Never merge or tag with any non-green check; after a wait loop run `gh pr checks N | grep -v -E 'pass|skipping'` and stop if it prints anything. Reason: finished is not passed.
- After a batch of merges, rerun the suite on main. Reason: green branches can be red together.
- Never pipe or truncate a gate or a listing (`pytest | tail && push`, `git merge | tail`) and act on it; read the full output. Reason: truncation hid red tests and conflicts.
- `grep -c` with zero matches exits 1 and breaks a following `&&`: use `|| true` or Python. Reason: the skipped step looks done.
- After resolving or auto-merging a CHANGELOG, `git diff origin/<base> -- CHANGELOG.md` must be additions only. Reason: one side dropped release sections.
- Stacked PRs: retarget the child to main before merging the parent, or avoid stacking. Reason: deleting the parent branch closes the child.
- Every PR is merged or closed; none left hanging. Reason: stale PRs rot and conflict.
- Do not let a review bot drive endless fix loops: cap rounds, fix real defects, note residual risk in one line. Reason: the lead owns the process.
- Keep tool litter (scratch files the engine must write) out of the repo via ignore rules, not per-agent deletes. Reason: each delete files an approval ticket.
- Schedule one-shot cloud triggers from a fresh `date -u` plus 2 minutes, and pass the repo's real default branch (`gh repo view --json defaultBranchRef`) to cloud runs. Reason: past times do not fire; a wrong branch yields "no diff".
- Decide every delegated ticket class yourself (section 6) and escalate to the owner only the owner-only classes: in one batch message, one proposed default per item, and never re-ask what was approved earlier. Reason: the owner's time is the bottleneck.

## Trial environment

Use a dedicated Python environment and set `PYTHONPATH` to the LazyTools checkout's `src` directory. Fast-forward that checkout to `origin/main` and print its commit before each run. Point `LAZYTOOLS_PROJECTS_STORE_DB`, `LAZYTOOLS_CODE_BRIDGE_DB`, and `LAZYTOOLS_CODE_BRIDGE_CONFIG` to the trial stores and config. Pass the trial approval registry via `--registry-db` and set `LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB` to the same registry in the MCP server environment. Provision the trial cards and preset there.

Use a throwaway repo and start the MCP server with `lazytools-orchestration-mcp --allow-unsafe`. Use the trial trace, report and load-metrics scripts to measure the runs. Keep trials off the official projects store.

Install this bundled skill with `from lazytools.skills.agent_skills import install_agent_skill; install_agent_skill("orchestrator")`.
