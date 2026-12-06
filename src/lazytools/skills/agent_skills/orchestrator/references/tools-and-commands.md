# Tools and commands: details that make a call succeed

Signatures are in `equivalence.md`. This file gives what each call needs to succeed the first time, what it returns, and the common refusals. Tool calls, flags, return shapes, store forwarding, and defaults verified on LazyTools v0.18.3 at `adad7fc`, 2026-12-05.

## Configuration the tools read

| Setting | Env var / flag | Default | Read by |
|---|---|---|---|
| Projects store | `LAZYTOOLS_PROJECTS_STORE_DB` (MCP `--config` key `projects_store_db`; `LAZYCEO_CEO_STORE_DB` as second choice) | MCP: **in-memory** (lost on restart); CLI registry fallback `~/.lazytools/projects.sqlite` | projects_*, dispatch_*, dispatcher |
| Bridge job store | `LAZYTOOLS_CODE_BRIDGE_DB` / `--db` | `~/.lazytools/code-bridge.sqlite` | every bridge command and tool |
| Approval registry | `--registry-db` (CLI) or env `LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB` (CLI and MCP; `dispatch_start` passes it on) | order: flag, env, `<db stem>.registry.sqlite` beside an explicit `--db` flag, else the projects store | tickets, cards |
| Bridge config | `LAZYTOOLS_CODE_BRIDGE_CONFIG` | `~/.lazytools/code-bridge.toml`; Codex concurrency defaults to 1, set `[concurrency] codex = N` | `[concurrency]`, `[cloud]`, `[cloud.codex.envs]`, `[cloud.claude.routines]` |
| Code root (confinement) | `LAZYTOOLS_CODE_ROOT` / `--config` `code_root` / `run --root` | process cwd | MCP code tools, `run` |
| Lessons DB | `LAZYTOOLS_KNOWLEDGE_DB` / MCP `knowledge_db`; dispatcher `--knowledge-db` | `~/.lazytools/knowledge.sqlite` (MCP); dispatcher and doctor fall back to `LAZYTOOLS_KNOWLEDGE_DB` | lessons_*, dispatcher |
| Projects tool profile | `LAZYTOOLS_PROJECTS_TOOLS=core|full` | `core` | which projects_* tools exist |
| Ticket TTL | `LAZYTOOLS_CODE_BRIDGE_TICKET_TTL` (seconds) | 4 hours, then expires as rejection (a task-scoped MCP host filters the child env and drops it) | tickets |
| Write tools | server flag `--allow-unsafe` | off (read-only) | every writer |

Start the MCP server: `lazytools-orchestration-mcp --allow-unsafe [--config cfg.json]`. `--list-tools` prints what it would serve and exits.

## Task fields (plan dicts for review_plan / promote / revise_plan)

| Field | Type | Meaning / rule |
|---|---|---|
| `text` | str, required | The brief. Exact text is the key for `schedule_task`, retire, reopen. |
| `acceptance_criteria` | list[str], required | Observable, able to fail. "Works", "tests pass" alone are refused as assurance-only. |
| `task_id` | str `[A-Za-z0-9_][A-Za-z0-9_.-]*` | Stable id; dependants and dispatcher events use it (`P/task_id`). Without it the id is `@<index>`. |
| `title` | str | Short; PR title on landing (else the brief's first sentence, cut to 72 chars). |
| `repo` | `owner/name` | Needed to dispatch and to `mark_landed`. |
| `dependency_ids` | list[str] | Task ids; cycles are refused. A failed dependency blocks its dependants (`blocked`) until it recovers. |
| `touches` | list[str] | Repo-relative paths or globs with `/` (no `..`, no drive letters). The dispatcher never runs two overlapping tasks at once; review warns about overlaps between independent tasks. |
| `checks` | list[str] | Commands the dispatcher runs in the task checkout after the job, each one executable plus arguments (`shell=False`: no pipes, redirections or chaining), env + `PYTHONPATH=src`, `check_timeout_s` timeout (default 15 minutes), must not modify tracked files; all must pass for `done`. Missing = accepted on any new commit. |
| `check_timeout_s` | int 60-7200 | Per-check timeout (default 900 s); a timed-out check is retried once after 30 s, a repeated timeout fails the task `check-timeout` with no repair job. |
| `max_check_retries` | int >= 0 | Repair attempts after a failing check (default 2; the agent gets the failing output), then one tier escalation. |
| `tier` | `basic|writing|thinking|critical` | Model ladder for the quota router. |
| `requested_profile` | str | `edit-and-run` for writers. A non-default profile forces local placement unless `requested_placement` says otherwise. |
| `requested_placement` | `local|cloud|auto` | Default `auto` (or `local` when a non-default profile is set). |
| `requested_network` | bool | Network for the job (off by default). |
| `engine_preference` | list of `codex`/`claude` | Overrides the project order. |
| `fallback` | `wait|allow` | `wait` = do not fall back to another engine when the preferred ones are over budget. |
| `parent_id`, `assigned_branch`, `review_of` | str | Advanced. `review_of` tasks are not dispatched by v1. |

## Projects tools: return shapes and refusals

- Write tools return a text that starts with `REJECTED:` on refusal (nothing written) — always read it. `projects_edit_task` / `projects_mark_landed` return `{"ok": false, "error": {"code", "message"}}` (`stale`, `conflict`, `invalid`, `forbidden`, `unavailable`).
- `projects_create`: owner must be `ceo|claude|shared`; returns "created ... AS A DRAFT".
- `projects_review_plan`: `{"ok", "findings", "warnings", "digest", "recorded"}`. `ok=false` -> fix findings and repeat; promote only with `ok` and `recorded` both true. Promote with identical arguments; any byte difference is refused.
- `projects_revise_plan`: `keep` = indexes to keep. Everything retirable not in `keep` is retired. Read indexes with `projects_schedule` first.
- `projects_schedule_task`: `expected_text` must equal the task's full text. Timestamps need an offset; `None` clears.
- `projects_gantt`: `{"text", "html_path"}`. The text spans 21 days back to 14 ahead and clips silently; the HTML spans everything. `out_path` needs write mode.
- `projects_close_task`: every contract `required_check` covered by its exact command; worker, `review_by` and `reviewer` all different; a required review given as `"REVIEW NOT PERFORMED (reason)"` is recorded, leaves the task open and flags it for the owner. Already-done = no-op.
- `projects_complete_todo`: refused on a task with a contract (use `projects_close_task`).
- `projects_mark_landed`: task `failed`, `todo` or `cancelled` (a retired task with a cancel disposition is refused) and unclaimed, or a claim whose lease expired or whose job was cancelled; has `repo`; full 40-hex merge commit; PR merged into the default branch at that commit (checked with `gh`: needs network and `gh` auth; error `unavailable` otherwise). Returns `landing` evidence and `reopened_task_ids` (dependants released from `blocked`).
- Unknown task keys are dropped without a finding; read the result back with `projects_get_task(project, task_id)` (core tool; fields `revision, status, checks, dependency_ids, touches, repo, requested_placement, requested_profile, requested_network, tier, title, text, acceptance_criteria`; unknown task -> error).
- Two different revisions: `projects_schedule(...).revision` fingerprints the whole schedule view; a task's own revision (for `projects_edit_task`) is the `revision` of `projects_get_task`. Quick-board and plain-string revised tasks may report `"0"`; always read it. Each edit returns the new revision.
- `projects_edit_task`: task `todo` and unclaimed; editable keys: `text`, `title`, `checks`, `acceptance_criteria`, `tier`, `dependency_ids`, `touches`, `engine_preference`, `repo` (not after a dispatch), `requested_placement`, `requested_profile`, `requested_network`, `check_timeout_s`; no null values; any other key is `invalid`.
- `projects_retire_task(project_id, task_index, expected_text, reason, disposition, superseded_by_task_index?)` (**full**): disposition `obsolete|superseded|wrong_plan`; only todo/claimed/failed; an active queue claim must be reconciled first. `projects_reopen_task(project_id, task_index, expected_text, reason)` (**full**): `failed` or retired (`cancelled`) -> `todo`, reason >= 30 characters, max 2 reopens per index.

## Dispatcher behaviour you must know

- Claims ready tasks (status `todo`, dependencies `done`, no `start_hold`, no overlapping running `touches`), places them (quota router + placement), launches `run` with the task's tier, profile and a `--session` alias, renews a 180 s lease each tick.
- Before a local clone it fetches `origin` and fast-forwards the source base if clean and on the default branch; otherwise it emits `waiting TASK source base is stale: WHY` and uses the current commit.
- After the job: commits leftover work (never `*.log`, `__pycache__`), runs `checks`; `done` needs a new commit and passing checks. Publishes `dispatch/<project>/<task>` in the source checkout. With `--land`: `git push origin <branch>` (never the default branch) and `gh pr create` (or push to the open PR).
- System failures (engine crash, stale heartbeat, DB lock, cancel) are retried once with the work preserved on `dispatch-attempt/<project>/<task>/<n>` and the same conversation resumed when possible. A failing check gets up to `max_check_retries` repair attempts (default 2) in the same conversation with the failing command and output, then one escalation to the next tier (`basic` -> `writing` -> `thinking` -> `critical`). (Note: `docs/code-bridge.md` still says check failures are not retried; the code does retry, `DEFAULT_MAX_CHECK_RETRIES = 2`.) Cloud tasks are not retried; only a landing refused because the base moved is retried once with the diff applied on the new base (`rebase-landed` / `rebase-land-failed`). A plain `cancel` of a dispatcher job is retried once with the preserved commit; `cancel --final` fails the task.
- A task without `checks` is accepted on any new commit: always give writer tasks a check.
- Cloud tasks: `run --where cloud --allow-cloud --branch BASE --open-pr --land`; accepted only if the job landed and every check passes in a fresh clone at the pushed commit.
- Refused tasks: those with a contract (`contract_id`) or `review_of` (`failed ... not supported by dispatch v1`).
- Events (dispatcher log / `dispatch_status.events`): `ready`, `claimed`, `placed`, `launched`, `waiting` (with reason: dependency, slot, cloud limit, quota, touches overlap, stale base, awaiting approval), `approval`, `retry`, `rerouted`, `preserved`, `committed`, `published`, `done`, `landed`, `land-failed`, `failed`, `blocked`, `cancelled`, `escalated`, `escalation_failed`, `flaky`, `check-timeout`, `rebase-landed`, `rebase-land-failed`, `reconciled`, `deferred`, `preserve-failed`, `doctor`, `doctor-warning`, `restart`.
- On Ctrl+C / SIGTERM / `dispatch_stop` it releases unsubmitted claims; submitted jobs keep running and the next dispatcher adopts them.

## Event and ticket payloads

- `dispatch_status` -> `{project, tasks_by_status, task_counts, running_jobs, pending_tickets, running, owner, events, log_path, launch_mode}`; `dispatch_doctor` -> `{ok, findings}`; `dispatch_start` -> `{ok, pid, launcher_pid, log_path, owner}` / `{ok:false, error, log_tail}` / `{ok:true, status:"starting"}`; `dispatch_stop` -> `{ok, running}`.
- `bridge_events` -> `{"events": [...], "cursor": "..."}`. Empty cursor = from now (open tickets are reported, finished jobs are not replayed). Pass back the cursor; a foreign cursor is refused. `timeout_s` 0-60.
- `bridge_pending` / `pending --json` -> list of `{approval_id, job_id, gist, command, reason, kind, created_at, expires_at, task_id?, action_digest?}`. Decide by `approval_id`; read `command` (what will actually run).
- `bridge_approve`/`bridge_reject`/`bridge_cancel` -> `{"ok", "exit_code", "output", "error"?}`. `ok=false` with "owner decision required" = class not delegated: leave it to the owner.

## Delegation

- MCP `delegate(...)` and CLI `delegate TASK --repo REPO` return an id and kind (`pipeline` or `job`). Pipeline ids are `owner/name/run`; job ids keep their bridge-job format. `delegate` chooses its own launch mode; `--launch-mode legacy` applies only to `run` and `dispatch`.
- Refused combinations: strict + cloud; read-only or review profile + cloud; cloud job without an explicit engine or with model/effort/tier; pipeline with model/effort/tier; cloud pipeline writer other than Codex. MCP also requires `allow_cloud=true` for `where=auto|cloud` (including its default) and refuses scoped tasks; the CLI has no `allow_cloud` delegate flag. A pipeline requires a `github.com` origin and `LAZYTOOLS_PIPELINE_GATE` to name an existing file.
- Read with `delegate_status(delegate_id, kind)` / `delegate-status --kind K ID`. Use bounded `delegate_wait(delegate_id, kind, timeout=300)` / `delegate-wait --kind K ID --timeout 300` calls. After `timed_out`, check `pending` / `bridge_pending`, then repeat the bounded wait. For `kind=pipeline`, poll `pending` / `bridge_pending` regardless of delegate status because it stays `running` while its local writer awaits approval; only `kind=job` exposes `awaiting_approval`.

## Single jobs outside a project

- MCP: `code_bridge_submit(task=..., cwd=REPO_OR_WORKTREE, engine="codex", tier="writing", session="name")` (`network` is the string `"on"|"off"` here, a bool only in task dicts; `pr`/`open_pr`/`land`/`rebase_ok` are cloud options and error on a local placement) -> `job_id` at once; follow with `bridge_events` or `code_bridge_status`; result with `code_bridge_result`. A task may not start with `@`.
- CLI: `lazytools-code-bridge run --engine codex --tier writing --cwd WORKTREE --task @brief.md --session NAME --wait-for-slot --detach`; then `wait JOB` or `wait-any`. Run it from inside the target worktree when relying on the default root.
- Cloud: add `where="cloud", allow_cloud=True, branch=BASE, land=True[, rebase_ok=True]` (MCP) or `--where cloud --allow-cloud --branch BASE --land [--rebase-ok]` (CLI). The brief must not contain local paths. Results come back only through landing (`apply`, `--land`, `cloud-sync`).
- Cloud via MCP: pass an explicit `engine`, inline task text (no `@file`), `cwd` under the code root. Cloud commands run outside the local approval gate; only the diff comes back.
- Opposite-engine review of a job: `review_of=JOB` / `--review-of JOB`, with a fresh session (no writer session alias). With only one engine installed the bridge picks `same-provider-fresh`: record that independence level.
- `bridge_publish(task="P/task_id", repo=LOCAL_CHECKOUT, branch=HEAD_BRANCH, base=BASE)` is for governed tasks only: it needs accepted writer and review evidence bound to the same commit, files a publication ticket (class usually `unknown`, so the **owner** decides; `ok: false` with the ticket in `output` until then), and on success opens a draft PR and posts a receipt comment. `bridge_apply(job, land=True)` commits, pushes and opens or updates a PR (it has no `rebase_ok`; use CLI `apply JOB --land --rebase-ok` after a moved base). Both change GitHub; neither merges. Cloud `review_of` jobs post their verdict as a PR comment.

## Two approval queues

Bridge tickets (`bridge_pending` / `bridge_approve` / `pending` / `approve --ceo`) are the ones jobs raise. Governed project tasks have a separate queue, `approvals_pending` / `approvals_decide(request_id, expected_action_digest, decision, reason)`, served only by a dedicated task-principal host (with `tasks_next_ready`, `tasks_claim`, `tasks_complete`). An ordinary orchestration host does not show them.

## Recovery recipes

| Symptom | Do |
|---|---|
| Codex crash `0xC0000409` / engine died | `git status` in the checkout; relaunch with a new `--session` (dispatcher does it once by itself) |
| Cloud job `failed` after a poll error (HTTP 429/5xx) but the provider finished | MCP `bridge_resync(job_id, reason)` then `bridge_cloud_sync()`; CLI `resync JOB [--reason R]` then `cloud-sync --manual` |
| Task `failed`/`cancelled` but its work is merged by hand | `projects_mark_landed` (dependants unblock) |
| Claimed task with no live job | `dispatch_status`; restart the dispatcher (it releases claims without a job) |
| Ticket refused "owner decision required" | tell the owner the ticket id, command and why it is needed; do nothing else |
| `dispatch_start` returns `ok:false` | read `log_tail`: usually doctor errors; run `doctor --json` |
| Doctor says "Run coder-hand provision" / "autonomy-config ..." | (older builds only) the owner runs `approver-credential init` and `approver-credential autonomy --mode supervised --preset with-production` (same `--registry-db` as the dispatcher) |
| Local task `done` but `land-failed` | push the retained `dispatch/<project>/<task>` branch and open the PR by hand (or restart the dispatcher with `--land`, which finishes pending landings); `mark_landed` does not apply to a done task |
| Cloud task fails "pass --branch" | the repo root is on a detached HEAD: check out the base branch |
| Cloud landing refused "origin/... has moved ... --rebase-ok" | the dispatcher retries once by itself; if `rebase-land-failed`, `apply JOB --land --rebase-ok`, then review as usual |
| Stop a task whose PR is already merged | `dispatch-stop --project P`; `cancel JOB --final --reason R`; `hold=True`; `projects_mark_landed` |
| `done` job still holds a slot or repository lock | Find a live worker whose arguments contain `--job-id JOB_ID` (`Get-CimInstance Win32_Process` on Windows; `ps -ef` on POSIX), then stop that process tree |
| Merge default branch into a PR head | MCP `pr_update(repo, pr)` / CLI `pr-update owner/repo#N [--json]` (statuses `up-to-date`, `updated`, `conflict`) |
