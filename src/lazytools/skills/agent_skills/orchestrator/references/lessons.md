# Lessons learned (what went wrong -> the rule that prevents it)

From the orchestrator trials (November 2026) and earlier incidents. Each line: what happened, then the rule.

## Board and plan

1. Two days of work were tracked on a trial board while the official weekly project stayed at 0 % and nobody looked at it. -> First action of every work block: read the official board; map the work to a task or add one before launching.
2. Finished work stayed "todo" for hours; new work was never on the plan. -> Update at every milestone: add -> date -> close, without being asked.
3. `revise_plan` without the full `keep` list retired live tasks. -> `keep` = every open index, read from `projects_schedule` just before.
4. A done task could not be dated, so it showed no bar. -> Date tasks while they are open.
5. Task checks named test files that did not exist; the task could never pass. -> Every check path must exist or be named in the brief as a file to create; run the check once before dispatch (it should fail before the work).
6. A check that ran the whole slow suite timed out; the repair attempt "fixed" it by weakening unrelated tests. -> Pick targeted checks that still cover the whole module the task changes; review for edits to tests the task did not need to touch.
7. A regression appeared only in CI because the task's checks covered only the touched file. -> Checks cover the module's full test group, not only the edited test.
8. Parallel tasks edited the same large module and produced repeated semantic conflicts. -> Declare `touches`; serialise tasks on the same files with dependencies; split hot modules.
9. A follow-up task started without its dependency and built on old code. -> Every task that needs another's output names it in `dependency_ids`.

## Dispatch and capacity

10. The system under test imported stale code all night (a detached worktree 15 fixes behind main). -> Print the imported commit before a run; refuse to run when it is behind `origin/main`.
11. Writer jobs fell back to Claude because the local Codex limit (default 1) was lower than `--parallel`. -> Set `[concurrency] codex = N` to match `--parallel`; set `engine_preference` and `fallback="wait"` on the project.
12. A script rewrote the bridge config on every run and silently dropped a hand edit. -> Config owned by a script is changed in the script.
13. A cloud dispatch failed because the repo root was on a detached HEAD. -> Repo roots stay on their base branch; run the doctor.
14. A cloud job was marked failed on one HTTP 429 poll although the provider finished. -> `resync JOB` + `cloud-sync --manual` before redoing work.
15. A failed dependency left dependants waiting forever and the run never ended. -> Watch for `blocked`; fix or `mark_landed` the root, or retire the branch of the plan.
16. A task's work reached main by hand after a false failure, but the task stayed failed and dependants had to be recreated under new ids. -> `projects_mark_landed`.
17. Setup commands handed to the owner pointed at a script that did not exist in that env. -> Run every command yourself once before handing it over.

## Events and tickets

18. Tickets sat unanswered for 30-70 minutes because the lead's waiter was not running or not restarted; leases expired and work was nearly lost. -> One persistent job stream (`bridge_events` loop or `wait-any --all-active --loop --follow`) plus a `dispatch_status` poll for dispatcher events, both started before the dispatcher.
19. The lead ran one waiter per job and one monitor per log although the single stream existed. -> Search capabilities before building; one stream per kind, never one per job.
20. Ten live runs were needed because unit-tested parts hid untested glue (tickets never reached the orchestrator). -> Run every new loop end to end once before calling it done; list every duty the lead used to do and check each has a new owner.
21. Routine commands (PowerShell-wrapped `git add`, compound `git add; git commit`, edits inside the checkout) raised tickets. -> When a routine class keeps ticketing, report the missing card rule; do not approve in a loop.
22. A transient store error was reported as `failed` while the job kept running. -> Check `code_bridge_status` before acting on a `failed` event with no job id.

## Review and landing

23. PRs were merged on green CI with unread bot findings that were real defects. -> Read every conversation, review and inline comment, untruncated; state fixed / still applies / not applicable for each.
24. The ack extraction and the merge ran in one shell command; findings that arrived in between were merged unread. -> Preview, read, then merge in a separate command.
25. Merges on a green local suite turned main red (other Python versions, type checks, docs). -> Every CI check green on the current head; confirm main green after the merge.
26. Review loops ran 10-12 rounds on narrower and narrower edge cases. -> Max 3 rounds; then only severe findings block (data loss, credential exposure, security bypass, wrong production behaviour); the rest is one line of residual risk or a follow-up issue.
27. The PR bot reviews only the first head. -> Re-check its findings against the final head; get the independent review on the final head.
28. A base library release changed an API and broke every dependent's CI. -> Run the dependents' suites against the candidate before tagging a base library.
29. Public PR bodies carried machine paths. -> Checks in PR bodies are written repo-relative; grep the diff and body for paths, ids and tokens.

## Engines and jobs

30. Codex crashes with `0xC0000409` a few seconds after a resume. -> Check `git status`, relaunch with a new session; the dispatcher retries once by itself.
31. Inside its sandbox Codex cannot write `.git`; every commit goes through a card or the dispatcher. -> Expect `git_local` tickets when cards are not provisioned; the dispatcher commits leftover work.
32. A retry without the failing output repeated the same failure. -> Repairs get the failing command and output (the dispatcher does this); a manual retry brief must include them.
33. A job waiting on a ticket was killed as stale. -> Fixed in the product; if seen again, it is a defect to report, not to work around.

34. The MCP consultant tools (`codex_ask`, `claude_ask`, `codex_code_review`, `claude_code_review`) refused repositories outside the server's code root, and could not read files outside it either. -> For a clone outside the code root, review through the bridge (`run --review-of JOB`, or a read-profile job with `--cwd` in that clone); paste content into consultant prompts when they cannot reach it.
35. The automatic continuation turn made a review-only job commit untracked files (it took them for unfinished work). -> Brief review-only jobs with "make no commits", and check `git status` / `git log` in the checkout afterwards.
36. `wait JOB` and `status JOB` print nothing useful until the job ends. -> Follow progress with `wait-any --all-active --loop` / `bridge_events` and read the job log (`~/.lazytools/results/<job>.log`) for detail.
37. The doctor blocked a real run with false positives (repo-less local tasks, an engine installed outside PATH; fixed upstream). -> A doctor finding that looks wrong is a defect to report and fix; never a silent reason for `--skip-doctor`. If you ever skip it, say so and why.
38. Load tests hit `database is locked` from the card registry (hundreds of per-job card copies in one document). Fixed by LazyBridge 1.11.1 (per-holder card documents): load test 5b, 20 tasks with three injected faults, had 0 locks and 0 tickets. -> If `database is locked` comes back, first check the installed LazyBridge version in the dispatcher's env; then report counts, do not chase it task by task.

## Lessons loop and authority

39. Lessons recorded through MCP are never used by a dispatcher started with `dispatch_start` (no `--knowledge-db`). -> For the lessons loop, start the CLI dispatcher with `--knowledge-db` set to the same path as the MCP knowledge store; record only sanitized, reusable findings (lessons are injected into future briefs, cloud ones included: no secrets, private data or raw logs). With `--knowledge-db` the dispatcher also records failure details automatically (pattern redaction only): if check output can contain private data, leave it off and record lessons by hand.
40. In `solo-dev` + `total` mode the CEO approval tool accepts pushes to the default branch, production tasks, deletes and merges (found in the review of this skill). -> The tool's acceptance is a ceiling, not authority; the always-reject list applies in every mode.

## Working style

41. Staging with `git add -A` published a log with private ids. -> Explicit paths only; grep the diff.
42. Monkeypatches and special cases piled up in one area. -> Fix the root; a third special case in the same place means redesign the rule.
43. Scaffolding grew faster than the product. -> Keep only what catches bugs or shortens request -> merged PR.

## 28/11 evening: developing through the system (owner was furious; never again)

44. The lead fixed PRs by hand and waited on CI serially for hours while the dispatcher sat idle; the owner noticed because work went faster as soon as the system ran it. -> Development itself goes through the official board and the dispatcher: queue the work, launch, review and land. Hand edits only for trivial fixes. A non-blocking reminder hook fires on code edits.
45. Results of a trial board (`weekend1`: 4 tasks done and merged) never reached the official board; the lead nearly re-created finished tasks. -> One board. Develop on the official board; write any trial result back the same day with a note or `mark_landed`. Before creating a task, read the board and the stored task fields.
46. 21 queued Gantt items were titles only (no repo, checks, placement). The dry run listed them `ready`: launching the project would have run them with 30-character briefs in the dispatcher's own repo. -> Before any dispatch, read every open task's stored fields; complete the runnable ones and put the rest on `projects_schedule_task(..., hold=True)`. `ready` in a dry run does not mean dispatchable.
47. `projects_edit_task` cannot set `repo`, `requested_placement`, `requested_profile` or `requested_network`, and a retired `task_id` can never be reused. -> To make a title-only task dispatchable: `projects_revise_plan` with the full task (new id, e.g. `-2`) and `keep` = every non-terminal index (todo AND claimed). Get placement and network right the first time: run the doctor before adding the next batch.
48. `expected_revision="0"` failed `stale` on a never-edited task: tasks get a revision when added. -> Read the revision from the stored task (Python: `_dispatch._tasks(ProjectTaskService(db), P)` -> `t.data["revision"]`; MCP `projects_get_task` now that F116 provides projects_get_task).
49. Check commands: `-p no:cacheprovider` was read by the doctor as a missing path; a quoted Windows path `"C:\Program Files\nodejs\npm.cmd"` lost its `\n` in the splitter; bare `npm` does not start with `shell=False`. -> No `-p` in checks (until #482); Windows paths in checks with forward slashes; call `"C:/Program Files/nodejs/npm.cmd" --prefix frontend test` (no `cd`). Prove a new check command through `_dispatch_workspace._split_command` + `subprocess.run(shell=False)` once.
50. The doctor refused cloud tasks whose `requested_network` differed from the repo's Codex Cloud environment, and warned on a missing preflight manifest. -> Run `cloud-preflight probe --repo PATH` once per repo before its first cloud batch; set `requested_network` to what the probe reports (LazyTools, LazyStudio: on).
51. Codex Cloud answered HTTP 429 to status polls for an hour with three dispatchers and a `wait-any` loop polling; the bridge marked 27 running cloud jobs `failed` and the dispatcher resubmitted each task (17 duplicates, one task ran 5 times; all completed, all wasted). Signs: `cloud status failed after 5 attempts: ... get_task_details`, then `waiting for the quota window [budget]` while `route --tier writing` shows quota well within limits. -> Until H5 and F119 land: at most one or two dispatchers with cloud work at a time, no extra cloud pollers. On those signs, stop: (1) stop the dispatchers; (2) `jobs --all --json` -> for each task keep the newest job with a `cloud_handle`, `resync` it with a reason; (3) `cloud-sync --manual`; (4) `cloud-stop` every older duplicate; (5) hold every task whose PR now exists (lesson 52); (6) dry-run, then restart one dispatcher.
52. `cloud-sync` opened the PRs but left the board tasks open: a dispatcher restart would have redone them (F118). -> After a manual recovery, hold each task that already has a PR (reason names the PR) and release it with `projects_mark_landed` after the merge.
53. Merging into main while cloud tasks on that repo were running made their landing fail (`origin/main has moved ... refusing to apply`), so the work had to be redone. -> Batch merges between cloud waves of the same repo, or accept the relaunch.
54. A cloud task that depends on another task's unmerged code starts without it. -> Land the dependency PR before the dependant is released (G13 waits for G1 to be merged, not only done).
55. A PR pinned a dependency's new major version (mcp 2.x) as mandatory; the owner rejected it: the ecosystem supports both. -> Briefs that touch dependency versions state the supported range explicitly (e.g. mcp 1.x and 2.x, like LazyTools CI) and ask for a compatibility shim, never a new mandatory major.
56. The 89 failing Studio backend tests looked like a PR regression; they failed identically on the base (environment: mcp 2.x installed). -> Before blaming a PR, run the same failing files on the base branch.
57. safe_merge refused dispatcher/cloud PRs without a `writer:` line, and the lead may not add that line to its own PR (that clears its own gate). -> Briefs and dispatcher PR bodies must declare `writer: codex` (or the engine) from the start; otherwise the owner merges or adds the line.
58. The trace harness crashed on the injected store lock and took the dispatcher down with it. -> Test tooling must survive the faults it injects; a crash in the harness is not a product failure, but check which process died.
59. The official dispatcher (default `--launch-mode auto` -> governed) refused a local repair attempt ('Governed local launch refused. No green release check ...'): repairs of cloud tasks run locally on the retained clone, and the task failed. The doctor did not warn (F121). -> Until release checks exist (C4/C5), start dispatchers with `--launch-mode legacy`.
60. A local retry after a Codex App Server crash resumed the crashed session and failed at once ('failed to read session metadata'), so the task failed after a completed cloud result (F122). -> If the dispatcher's retained cloud result passes the checks, land it yourself (push the branch, PR with `writer: codex`), then `projects_mark_landed` after merge. Otherwise reopen the task (it starts a fresh attempt).
61. A task check listed whole test files that also held unrelated pre-existing failures; the work was right but the task failed. -> Before writing a check, run it on the base: it must fail only for the reason the task fixes. Name exact test ids when a file carries other failures, and queue those failures as their own task.
