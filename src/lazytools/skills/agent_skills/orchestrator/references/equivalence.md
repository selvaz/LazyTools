# MCP <-> CLI / Python equivalence

Verified against LazyTools `main` on 2026-11-28 (`lazytools-orchestration-mcp --allow-unsafe --list-tools`, every `lazytools-code-bridge <cmd> --help`, `lazytools-projects --help`, the provider sources).

How the sides relate:
- Code-bridge MCP tools (`code_bridge_*`, `bridge_*`, `pr_*`) run the `lazytools-code-bridge` CLI in a child process, so behaviour is identical for the flags they pass.
- Projects MCP tools are the methods of `lazytools.connectors.projects.ProjectsTools` (Python); calling the method is the Python path: `ProjectsTools(store_db=PATH, allow_write=True, profile="full").projects_xxx(...)`. The only projects CLI commands are `lazytools-projects close-task` and `python -m lazytools.projects.gantt`.
- `dispatch_*`, `lessons_*` are implemented in private modules (`lazytools.code_bridge._mcp_dispatch.DispatchTools`, `._mcp_knowledge.KnowledgeTools`); usable from Python but not a public API.
- Server flags: write tools need `--allow-unsafe`; tools marked **full** need `LAZYTOOLS_PROJECTS_TOOLS=full`. MCP code tools are confined to `code_root` / `LAZYTOOLS_CODE_ROOT`.

Legend: `=` same operation; `~` partial (some options only on one side, listed under Gaps); `-` missing (a Gap).

## Board and plan

| Operation | MCP tool (args) | CLI / Python | |
|---|---|---|---|
| List projects | `projects_list(status?, owner="default")` | `ProjectsTools.projects_list` | = |
| Project record | `projects_get(project_id)` | `ProjectsTools.projects_get` | = |
| Tasks with index, text, dates | `projects_schedule(project_id)` | `ProjectsTools.projects_schedule` / `lazytools.projects.schedule.project_schedule_view(store, id)` | = |
| Counts line | `projects_board_summary(project_id)` | `ProjectsTools.projects_board_summary` | = |
| Text timeline | `projects_timeline(owner?, blocked_reasons?)` | `ProjectsTools.projects_timeline` | = |
| Gantt text + HTML | `projects_gantt(owner="all", include_closed?, out_path?, project_ids?)` | `python -m lazytools.projects.gantt --store DB [--out F] [--text] [--project P] [--all-statuses]` | = |
| Notes (read) | `projects_notes(project_id, limit?)` **full** | `ProjectsTools.projects_notes` | = |
| Add note | `projects_add_note(project_id, text, origin?)` | `ProjectsTools.projects_add_note` | = |
| Create draft | `projects_create(project_id, title, objective, owner?, size?, risk?, process?, classification_rationale?, engine_preference?, fallback?)` | `ProjectsTools.projects_create` | = |
| Review plan | `projects_review_plan(project_id, observable_result, deadline, subtasks)` | `ProjectsTools.projects_review_plan` | = |
| Promote | `projects_promote(project_id, observable_result, deadline, subtasks)` | `ProjectsTools.projects_promote` | = |
| Add tasks / retire others | `projects_revise_plan(project_id, reason, new_tasks, keep?)` | `ProjectsTools.projects_revise_plan` / `lazytools.projects.plan_edit.revise_plan` | = |
| Edit unclaimed task | `projects_edit_task(project, task_id, expected_revision, changes, reason)` | `ProjectTaskService(db).edit_task(principal, ...)` | ~ (revision unreadable, Gap G6) |
| Mark landed | `projects_mark_landed(project, task_id, pr_url, merge_commit, reason)` | `ProjectTaskService(db).mark_landed(principal, ...)` | = |
| Task dates / hold | `projects_schedule_task(project_id, task_index, expected_text, reason, planned_start_at?, due_at?, hold?)` | `plan_edit.set_task_schedule` | = |
| Project deadline | `projects_set_deadline(project_id, target_completion_at, schedule_timezone?)` | `ProjectsTools.projects_set_deadline` | = |
| Owner label | `projects_set_owner(project_id, owner)` | `ProjectsTools.projects_set_owner` | = |
| Retire / reopen task | `projects_retire_task`, `projects_reopen_task`, `projects_reopen_done_task` **full** | `ProjectsTools.*` / `plan_edit.*` | = |
| Pause / resume / close project | `projects_pause`, `projects_resume`, `projects_close` **full** | `ProjectsTools.*` | = |
| Quota, brake, cost, jobs | `projects_quota(engine)`, `projects_brake_status(project_id, engine)`, `projects_cost_report(project_id)`, `projects_jobs(project_id)`; `projects_set_brake_enabled` **full** | `ProjectsTools.*` | = |

## Contracts, verification, closing

| Operation | MCP tool | CLI / Python | |
|---|---|---|---|
| Open contract | `projects_open_contract(project_id, task_index, repo, observable_result, acceptance_criteria, required_checks, risk, allowed_effects, requires_review?, review_waiver?, base_branch?)` | `lazytools.projects.contracts.open_task_contract` | = |
| Read contract | `projects_find_contract(project_id, task_index)`, `projects_get_contract(contract_id)`, `projects_repos_for_project` **full** | `contracts.find_contract_for_task`, `get_task_contract` | = |
| Close with evidence | `projects_close_task(project_id, task_index, checks, reason, reviewer, review?, review_by?, worker?)` | `lazytools-projects close-task P IDX --check "CMD=pass\|fail[:DETAIL]"... --reason R --reviewer X [--review T --review-by Y] [--worker W] [--db DB]` | = |
| Close a no-contract task | `projects_complete_todo(project_id, task_index, summary)` | `task_claims.complete_todo_without_verification(store, P, idx, summary)` | = |
| Read verification | `projects_get_verification(job_id)`, `projects_get_verification_for_contract(contract_id)` **full** | `lazytools.projects.verification.*` | = |
| Accept / rework / block | `projects_accept_verification`, `projects_request_rework`, `projects_block_verification` (job_id, reviewer, reason) **full** | `verification.accept / request_rework / block` | = |
| Close accepted | `projects_close_accepted_task(project_id, task_index, verification_id)` **full** | `task_claims.close_accepted_task` | = |
| Retry review / harness | `projects_retry_review(job_id)`, `projects_retry_harness(job_id)`, `projects_reopen_for_empty_review(job_id)` **full** | `verification.*` | = |
| Publication receipts | `receipts_get(receipt_id)`, `receipts_verify(receipt_id, live?)` | `lazytools-code-bridge verify-receipt ID\|FILE [--live] [--public-key K]` | ~ (get: Gap G7) |

## Dispatcher

| Operation | MCP tool | CLI | |
|---|---|---|---|
| Preflight | - | `doctor --project P [--repo-root SLUG=PATH] [--land] [--json]` | - Gap G1 |
| Start | `dispatch_start(project, repo_roots?, worktree_root?, land?)` (always `--supervise --json`, detached) | `dispatch --project P --supervise --json [--land] [--repo-root] [--worktree-root] [--parallel N] [--once] [--dry-run] [--knowledge-db] [--lease-*] [--stale-minutes] [--launch-mode]` | ~ Gap G2 |
| Status | `dispatch_status(project, last_n=50)` | - (read the log `~/.lazytools/results/dispatch-*.jsonl`, `jobs`, `pending`) | - Gap G3 |
| Stop | `dispatch_stop(project)` | - (Ctrl+C / SIGTERM of the foreground process) | - Gap G4 |
| Lessons | `lessons_search(query, limit?)`, `lessons_record(topic, what_worked, gotchas?)` | - (dispatch reads/writes them with `--knowledge-db`) | - Gap G5 |

## Jobs, events, tickets

| Operation | MCP tool | CLI | |
|---|---|---|---|
| Submit a job | `code_bridge_submit(task, cwd?, engine?, where?, tier?, model?, branch?, pr?, open_pr?, land?, rebase_ok?, review_of?, allow_cloud?, profile?, network?, launch_mode?, task_id?, claim_token?, session?)` (local jobs always detached) | `run --cwd C --task T [--engine] [--where] [--tier] [--model] [--effort] [--branch] [--pr] [--open-pr] [--land] [--title] [--allow-cloud] [--profile] [--network] [--session] [--detach] [--wait-for-slot] [--strict] [--require-fresh] [--timeout] [--max-wall] ...` | ~ Gap G8 |
| Status / result | `code_bridge_status(job_id)`, `code_bridge_result(job_id)` | `status JOB --json`, `result JOB --json` | = |
| List jobs | `bridge_jobs(all?)` | `jobs [--all] --json` | = |
| Event stream | `bridge_events(cursor?, timeout_s?)` (cursor; max wait 60 s; read-only) | `wait-any --all-active --loop --follow --json` (blocking stream); `wait JOB` (one job). Both also finish cloud jobs (land, push, PR, review comment) | ~ Gap G16 |
| Dispatch task ids | `dispatch_status` returns qualified `P/task_id` | `projects_edit_task` / `projects_mark_landed` take bare `task_id` | note |
| Pending tickets | `bridge_pending()` | `pending --json` | = |
| Approve as CEO | `bridge_approve(ticket, reason)` | `approve TICKET --ceo --reason R` | = |
| Reject as CEO | `bridge_reject(ticket, reason)` | `reject TICKET --ceo --reason R` | = |
| Approve/reject as owner | - (by design) | `approve TICKET`, `reject TICKET --reason R` (owner shell) | by design |
| Cancel | `bridge_cancel(job, reason)` | `cancel JOB --reason R [--timeout S]` | = |
| Route explain | `bridge_route(tier, engine?, where?, needs?)` | `route --tier T [--engine] [--where] [--needs] [--cwd] [--session] [--model] [--effort] [--review-of]` | ~ Gap G9 |
| Models | `bridge_models()` | `models [--probe-claude] --json` | = (probe CLI only, costs quota) |
| Autonomy report | `bridge_autonomy(week?, since?, until?)` | `autonomy [--week W \| --since D] [--until D] --json` | = |
| Capabilities | `capabilities_search(query?)` | `capabilities [QUERY]` | = |
| Named sessions | `code_sessions_list / bind / rename / forget` | - | - Gap G10 |

## PRs and cloud

| Operation | MCP tool | CLI | |
|---|---|---|---|
| PR events | `pr_watch_poll(pulls, no_ci?)` (one poll) | `watch owner/repo#N... [--json] [--no-ci] [--until HH:MM] [--interval S] [--request-review TEXT]` (loop) | ~ Gap G11 |
| Review-fix loop | `pr_navigate(repo, pr, reviewer_cmd, checks, max_rounds?)` | `navigate --repo O/R --pr N --reviewer-cmd C --checks CMD [--max-rounds] [--fix-engine]` | ~ (`--fix-engine` CLI only) |
| Publish reviewed commit | `bridge_publish(task, repo, branch, base?)` | `publish --task T --repo R --branch B [--base] [--ticket ID \| --retry-ticket ID] [--request-only]` | ~ Gap G12 |
| Apply cloud diff | `bridge_apply(job, land?)` | `apply JOB [--land] [--branch] [--worktree] [--rebase] [--rebase-ok] [--source]` | ~ |
| Reconcile cloud jobs | - | `cloud-sync [--manual]`, `resync JOB` | - Gap G13 |
| Cloud admin | - | `cloud-envs`, `cloud-preflight`, `cloud-setup`, `cloud-stop` | - Gap G13 |

## Consultants and code maps (same server, not orchestration state)

`codex_ask`, `claude_ask`, `codex_code_review`, `claude_code_review`, `codex_review_changes`, `codemap_map`, `codemap_search`: MCP tools over LazyBridge engines and RepoMap. Their CLI counterpart for a read-only review is a bridge job: `run --profile read --engine codex --task ...`. Not part of this equivalence audit.

## Owner-only CLI (intentionally no MCP tool)

`approver-credential init | provision-automatic | provision-coder | autonomy (--show | --mode supervised|total [--preset])`, owner `approve`/`reject` without `--ceo`, `setup-skill`, `prune-sessions`. An agent never runs these unless the owner asks in chat.

## Gaps (operations on one side only)

| # | Operation | Missing side | Proposed fix |
|---|---|---|---|
| G1 | Project doctor | MCP | `dispatch_doctor(project, repo_roots?, land?)` returning the `--json` findings. Today `dispatch_start` only shows doctor errors in `log_tail` after failing to start. |
| G2 | Dispatcher options `--parallel`, `--once`, `--dry-run`, `--knowledge-db`, `--lease-*`, `--stale-minutes`, `--launch-mode` | MCP | Add the optional arguments to `dispatch_start` (and a `dry_run` that returns the launch order). Without `--knowledge-db` an MCP-started dispatcher never uses lessons. `--skip-doctor` stays CLI-only on purpose. |
| G3 | Dispatcher status (board by status, project tickets, owner, recent events) | CLI | `lazytools-code-bridge dispatch-status --project P [--last N] --json`, same payload as `dispatch_status`. |
| G4 | Graceful dispatcher stop | CLI | `lazytools-code-bridge dispatch-stop --project P` writing the same stop file. |
| G5 | Lessons search/record | CLI | `lazytools-code-bridge lessons search Q` / `lessons record --topic --what-worked [--gotchas]` over the same knowledge DB (`LAZYTOOLS_KNOWLEDGE_DB`). |
| G6 | Read a task's stored fields: `task_id`, `revision`, `checks`, `dependency_ids`, `touches`, `repo` (needed by `projects_edit_task`, `projects_mark_landed`, dispatcher events, and to catch a dropped `checks` key) | MCP (no read tool returns them; `projects_schedule` gives index and text only). Python: `Store(db).read("blackboard:project:<id>")` | Add `task_id`, `revision`, `repo`, `dependency_ids`, `touches`, `checks` to `projects_schedule` tasks (or a `projects_task(project, task_id)` read). |
| G7 | Read a receipt | CLI (`verify-receipt` verifies only) | `verify-receipt --show` or a `receipt` command printing the record. |
| G8 | `run` options `--title`, `--effort`, `--routine`, `--needs`, `--timeout`, `--max-continuations`, `--max-wall`, `--wait-for-slot`, `--strict`, `--require-fresh`, `--no-brief-check` | MCP | Add the safe ones to `code_bridge_submit` (title, effort, needs, timeout, max_wall, wait_for_slot, strict, require_fresh). |
| G9 | `route` options `--session`, `--model`, `--effort`, `--review-of`; `--cwd` is fixed to the code root | MCP | Add them to `bridge_route` (cwd settable inside the code root). |
| G10 | Named session list/bind/rename/forget | CLI | `lazytools-code-bridge sessions list|bind|rename|forget`. |
| G11 | Continuous PR watch with `--request-review` | MCP (single poll only, no review request) | Acceptable as poll; add `request_review` text option. |
| G12 | Publish `--ticket`, `--retry-ticket`, `--request-only` | MCP | Add `ticket`, `retry_ticket`, `request_only` arguments to `bridge_publish`. |
| G13 | `cloud-sync`, `resync`, `cloud-stop`, `cloud-envs`, `cloud-preflight`, `cloud-setup` | MCP | At least `bridge_cloud_sync()` and `bridge_resync(job, reason)` (recovery after a provider error) and read-only `bridge_cloud_envs()`. |
| G14 | Choosing the approval registry (where cards and the autonomy preset live) | MCP (no `--registry-db`, no env var): an MCP-started dispatcher, its doctor and jobs use the default registry (the projects store) | One env var (for example `LAZYTOOLS_CODE_BRIDGE_REGISTRY_DB`) read by CLI and MCP alike, passed to the dispatcher by `dispatch_start`. |
| G16 | Cloud job finishing as a side effect of waiting | MCP (`bridge_events` never lands a cloud job; only `bridge_apply` does, per job) | A `bridge_cloud_sync()` tool (G13), or document that MCP users must apply each cloud job. |
| G17 | Merge, main-CI check and tagging | both (outside the orchestration server; `gh`/git) | Acceptable by design (lead-only actions); a read-only `pr_merge_readiness(repo, pr)` that lists checks and every comment would make the merge gate equal on both paths. |
| G18 | Governed project tasks queue (`tasks_next_ready`, `tasks_claim`, `tasks_complete`, `tasks_route_clear`, `approvals_pending`, `approvals_decide`) | CLI (Python: `ProjectTaskService`, `ProjectTaskApprovals`); MCP only on a dedicated task-principal host | CLI commands for the owner/orchestrator side (`approvals pending/decide`). |
| G15 | Projects operations as shell commands | CLI (Python only, except close-task and gantt) | Optional: `lazytools-projects list/schedule/revise/schedule-task/complete-todo/mark-landed`. Low priority: the Python path exists. |
