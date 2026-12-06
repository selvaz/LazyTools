# Changelog

All notable changes to this project will be documented in this file.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

## [0.18.4] - 2026-12-05

### Changed
- Teach the shipped agent-operations skill the unified delegation and draft-PR pipeline workflow, including job-state recovery pitfalls.
- Moved the verified LazyCEO ref to v0.3.1 (pins LazyTools v0.18.3).
- Moved the verified LazyTools ref to v0.18.3 (bridge auto-mode unknown-class denial, delegate pipeline launch fixes).
- Make the shipped orchestrator skill consistent with v0.18.3 commands, monitoring, delegation, stores, concurrency, and safety rules.

## [0.18.3] - 2026-12-05

### Changed
- Auto-mode writer requests use matching cards first. Commands that contain an unknown segment need card coverage for every segment. Deny uncovered unknown requests without opening a ticket. Classified requests without a matching card open a ticket for the CEO or owner and preserve the escalation reason.
- Moved the verified LazyTools ref to v0.18.2 (delegate() facade, pipeline local writer, bridge reliability fixes).
- Let the pipeline Codex Cloud writer fall back to the code bridge's `[cloud.codex.envs]` repository mapping.

### Fixed
- Make pipeline delegation derive useful PR titles, report live phase and step progress, and reject missing gate or cloud-environment settings before spawning a writer.

## [0.18.2] - 2026-12-05

### Added
- Added a unified `delegate()` facade with matching CLI and orchestration MCP tools for pipeline and single-job delegation.
- Added a local pipeline writer that runs detached Codex or Claude jobs through the code bridge and publishes their committed branches.
- Ported the checkpointed draft PR pipeline into LazyTools with the lazytools-pipeline CLI, portable runtime settings, and a runbook.
- Improved pipeline recovery from stale PR heads and CI outages, validated local reviewer and gate setup before saving run state, and made the default workspace independent of the current directory.

### Changed
- Call the local mode that uses bridge approvals without a verified runtime release `bridge-gated`. Continue to accept `--launch-mode legacy` and existing job and session records (F118).
- Moved the verified LazyCEO ref to v0.3.0 (LazyTools 0.18.1 + LazyBridge 1.12 migration).
- Moved the verified LazyTools ref to v0.18.1 (read-only Codex reviews can read again, #582).
- Every writer job (local, cloud and dispatcher-launched) now starts with one shared "ask the minimum" preamble; review and read-only jobs do not. Refreshed the shipped skills (auto mode, explicit model choice, bridge-only writes, owner-only escalation, bounded waits) and documented the preamble in `docs/code-bridge.md`.

### Fixed
- Deny nested bridge and provider cloud launches at the bridge approval gate and Claude shell hook. Block nested bridge CLI launches from local job environments, and include a reason in every approval ticket shown by the bridge (F121).
- Fixed the code bridge's default confinement root to use the Git top-level
  directory of `--cwd`, so jobs can start from an unrelated shell directory
  (F117).
- Reap local bridge subprocess trees at turn end and diagnose terminal jobs that still own a repository lock. Reclaim stale locks when the recorded process is gone or its PID has been reused (F124).
- Resume writers that hit a turn or time limit with uncommitted changes, and ask them to review and commit their work before continuing (F123).
- `lazytools-code-bridge run --detach --wait-for-slot` keeps its queue waiter in the detached worker and bounds the wait with `--slot-timeout` (six hours by default). Queued jobs stay visible and cancellable while waiting, then start when their engine slot frees (F126).

## [0.18.1] - 2026-12-05

### Changed
- Moved the verified LazyTools ref to v0.18.0 (LazyBridge 1.12.0).

### Fixed
- Preserved Codex rollout usage from failed turns without charging a resumed thread's previous turn again, and reported the actual terminal status for claimed project jobs when result persistence fails.
- Added end-to-end coverage for claimed local-job usage across bridge status, job listings, and project cost reports.
- Codex auto-mode jobs now block SSH pushes through runtime-added remotes and direct URLs even when longer user `pushInsteadOf` rules take precedence.
- Preserve ignored files when a cloud apply fails while recording its worktree ownership marker.
- Updated documentation install snippets to the verified LazyTools v0.18.0 and LazyBridge 1.12.0 release set.
- Keep Codex's shell tool available for read-only code reviews and consultations so it can inspect repository files inside the read-only sandbox. Legacy consultations regain native web search, while governed consultations stay offline because governed Codex launches cannot enforce network routes.

## [0.18.0] - 2026-12-05

### Added
- Recorded engine-reported token usage and available cost on settled code-bridge jobs, and exposed it in JSON job views and project cost reports (#531).
- Combined project dispatcher events with job events in `wait-any --project` and `bridge_events(projects=...)`, using one resumable event cursor.
- Add owner-issued merge cards and opt-in dispatcher automatic merging after current-head review, green CI, and owner-controlled repository gates.
- Added opt-in opposite-engine reviews for dispatcher-landed pull requests, including bounded repair attempts and review status events.
- Added blocking `dispatch_wait` MCP and `dispatch-wait` CLI interfaces for project tickets and actionable dispatcher events.
- Changelog entries are now one fragment file per PR in `changelog.d/`, checked in CI and assembled into `CHANGELOG.md` at release by `tools/changelog_assemble.py`, so open PRs no longer conflict on `[Unreleased]`.

### Changed
- Default local code-bridge writers to native auto approvals. The `--strict` flag now also selects the strict approval profile. Keep Claude's sensitive requests on the bridge approval gate, apply per-job Git and GitHub publishing overrides to Codex, and show Codex auto-review decisions in job results.

### Fixed
- Made cloud apply release branches held by verified bridge worktrees and print the exact detach command when another checkout holds the branch (#337).
- `lazytools-code-bridge pending` now prints approval item context readably and safely: quotes and backslashes stay as written, while control characters (including C1 controls), format characters such as bidi overrides, and other non-printable code points are shown as `\xNN` / `\uNNNN` escapes. A truncated change list no longer counts objects after the cut marker as malformed entries (#565).
- Preserved unknown project cost for the first job to resume a Claude session without a recorded cost baseline (#548).
- Used the project task title for pull requests opened by cloud-dispatched jobs, with the brief's first line as a fallback.
- Made task `engine_preference` a hard routing constraint unless the task explicitly allows fallback.
- Kept unnamed Claude jobs on a durable internal session so turn-limit continuations resume the failed request's conversation.
- Isolated simultaneous quick-run branches, allowed stored quick-job results to be read, and told writers which Python interpreter runs required checks (#532).
- Continued Claude Code jobs that reach their agentic turn limit when they leave committed progress, using the existing continuation and wall-clock budgets; added configurable per-turn limits to local launches.
- Passed redacted approval-ticket rejection reasons and expiry guidance back to code-bridge agents.
* Preserve CEO rejection attribution in the shared approval ticket, including when the registry and job store use the same database.
- Count Codex reasoning from the actual task boundary when compaction writes a mid-turn context.
- Report lifetime project token usage separately by engine and preserve usage across claimed-job status views.
- Make cloud apply worktree recovery require the recorded base commit, preserve clean operator commits and ignored files, clean up failed ownership-marker writes safely, and clearly reject Git older than 2.36.

## [0.17.2] - 2026-11-29

Requires LazyBridge >= 1.11.0.

### Added
- `lazytools-code-bridge quick` and the `bridge_quick` MCP tool: a checked, opposite-engine-reviewed speed path for small low-risk changes (#519); it waits for a free local slot (#524) and its review covers the full base..head diff (#525).

### Changed
- Updated the verified LazyTools ecosystem ref to `v0.17.1` (#518).
- Classified checkout-confined cleanup and Git index/worktree restoration as delegated `checkout_local` actions, including read-only compound commands (#520).
- Fixed Windows approval test fixtures by using LF line endings and a directory junction (#520).

### Fixed
- Made expired Claude CLI authentication explicit in quota telemetry, routing, dispatch events and doctor findings, and redacted credentials in those messages (#521).
- Allowed opposite-engine reviews with stale or unreadable telemetry (with a warning) and surfaced the underlying quick job failure ahead of bridge warnings (#526).

## [0.17.1] - 2026-11-29

Requires LazyBridge >= 1.11.0.

### Fixed
- Kept the MCP server importable without the optional MCP SDK and its AnyIO dependency (#522); the 0.17.0 released-artifact composition job failed on it.
- Dispatcher checkouts are created atomically, incomplete checkouts are replaced before launch, and settlement refuses to commit tracked-file deletions the job did not make (#517).

## [0.17.0] - 2026-11-29

Requires LazyBridge >= 1.11.0.

### Added
- Bundled agent skill `orchestrator`: operating manual for an agent that runs a project through the projects board, dispatcher, tickets and landing, with an MCP/CLI equivalence table and the list of operations available on one side only. `install_agent_skill` now copies a skill's whole folder, including `references/`.
- Added an MCP `dispatch_doctor` tool for running project dispatch checks (#483).
- Added a `projects_get_task` tool for reading a task's stored fields (#484).
- Allowed unclaimed todo tasks to be edited with repository and routing fields (#488).
- Added `dispatch-status` and `dispatch-stop` CLI commands (#491).
- Added the writing engine to locally and cloud-landed pull request bodies (#492).
- Added `bridge_cloud_sync` and `bridge_resync` MCP tools for cloud recovery (#497).
- Added `pr-update` to merge the default branch into a pull request branch (#505).
- Added a configurable task check timeout and one retry for timed-out checks (#509).

### Changed
- Verified compatibility with LazyBridge 1.11.1 without raising the minimum dependency (#481).
- Made dry runs and doctor report incomplete open tasks without blocking ready tasks (#490).
- Made doctor check release evidence for governed task launches before dispatch (#493).
- Updated the orchestrator skill with operational lessons from 28 November (#495).
- Made doctor give contextual task-editing guidance for local paths in cloud briefs (#500).
- Preferred stable Codex executables unless `CODEX_BIN` overrides discovery, and warned when only a prerelease is available (#502).
- Made queued local launches visible, recoverable when their waiter dies, and serviced in FIFO order (#507).
- Made doctor report task-scoped findings for held tasks as warnings (#508).
- Made operator-cancelled jobs fail without automatic retries and allowed stale or cancelled claims to be marked landed (#513).
- Restricted `pr-update` in task contexts and configured GitHub CLI credentials for its Git operations (#514).

### Fixed
- `doctor` fix hints for a missing coder hand or autonomy preset name the real command, `approver-credential autonomy`.
- Made MCP `dispatch_start` use the requested working directory and recognize the dispatcher owner on Windows (#475).
- Stopped documentation builds on different refs from cancelling one another or an active deployment (#478).
- Recognized Windows shell wrappers whose paths contain doubled separators (#479).
- Warned about delegated autonomy classes without live cards and stale hands, and reissued hands when cards are missing (#480).
- Stopped doctor treating values of pytest options as missing test paths (#482).
- Recovered committed work after an engine crash with an unknown outcome and verified it before publication (#485).
- Retried transient cloud provider errors during status, diff, and apply calls within the provider timeout (#486).
- Preserved Windows path backslashes and quoted arguments when splitting acceptance commands (#487).
- Kept jobs running through repeated cloud polling failures and adopted reusable jobs before resubmitting (#489).
- Retried failed native sessions with a fresh session while preserving the checkout and failure context (#494).
- Kept Codex CLI error logs out of repositories by moving changed logs to the bridge directory (#496).
- Isolated Git test fixtures from global ignore rules that hide `error.log` (#498).
- Recognized PowerShell's exit-code guard in routine wrapped commands without accepting ambiguous separators (#499).
- Added linked-worktree Git metadata directories to Codex writable roots (#501).
- Reopened automatically dependency-blocked tasks when their prerequisite is marked landed (#503).
- Avoided retrying timed-out cloud apply operations and narrowed transient error matching (#504).
- Allowed unclaimed cancelled tasks to be marked landed (#506).
- Hardened dead queued-worker recovery against PID reuse and races with completed jobs (#510).
- Isolated the test suite's quota cache from the real home directory (#512).
- Retried cloud landing once when the base moved, reporting conflicts without scheduling repair (#515).

## [0.16.0] - 2026-11-28

Requires LazyBridge >= 1.11.0.

### Added
- Orchestration MCP server `lazytools-orchestration-mcp` (#413) with fleet tools (#408), `bridge_events` ticket and job event channel (#418), knowledge `lessons_*` (#419), `pr_*` (#424), approval tickets pushed as MCP notifications (#445), and the `dispatch` provider: `dispatch_status`, `dispatch_start`, `dispatch_stop` (#468).
- `lazytools-code-bridge doctor --project P`: checks repo roots, cloud environments, engine CLIs, stores, approver credential, cards and preset, gh auth and check paths before dispatching; `dispatch` refuses to start on errors (#471).
- `dispatch --land` pushes accepted task branches and opens their PRs (#414); `dispatch --supervise` restarts after unexpected errors (#468); per-project dispatcher owner lock (#468).
- CEO autonomy modes (supervised, total) on owner approval cards (#411); card class `edit_in_checkout` for file edits inside the job checkout, delegated by `solo-dev` (#470); compound shell commands approved segment by segment with LazyBridge `split_command` (#473); PowerShell-wrapped commands recognised (#452).
- Bounded verify loop: a failed acceptance check goes back to the same agent, then escalates (#447, #460); edit a queued task in place (#454); record work landed by another path (#455).
- `watch --no-ci` (#407); orchestrator overview document (#463, #464).

### Changed
- Capacity-driven dispatch: every runnable task within real local and cloud capacity (#462); never two tasks with overlapping `touches` at once (#461).
- Routing waits for a busy preferred engine instead of falling back over budget (#451); a repair retry resumes its session only when a fresh attempt would pick the same engine (#469); a retry with nothing to resume is routed again (#459).
- Dispatcher split into launch, workspace and loop modules (#443).
- Heartbeat Store writes throttled to one per 15 s plus tool start/finish (#472).

### Fixed
- Recovery from any dispatcher or job interruption within one short lease (#453, #441, #446); jobs waiting for approval are not cancelled as stale (#466); a failed dependency blocks its dependents and the run ends (#467).
- A busy projects store is retryable, not a task failure (#444, #412); failure classification after native-session retries (#458).
- Short PR titles and no local paths in PR bodies (#449, #457).
- Doctor: tasks without `repo` (local) use the dispatcher's checkout, and engines are detected with the bridge's own resolver (#476).

### Also in this release
- `lazytools-orchestration-mcp --allow-unsafe` sends each new approval ticket to the client as `notifications/message`, read from the same event source as `bridge_events`.
- `dispatch --land` titles the PR with the task's `title` (plans now keep that field) or the first sentence of its first line, at most 72 characters, and hides absolute local paths in the published check list.
- `dispatch` fetches the source repository's origin and fast-forwards its clean base branch before creating a task clone, so later tasks include PRs merged meanwhile; a source it cannot update is reported as `waiting <task> source base is stale: <why>`, and the dispatch receipt records `base_commit`.

## [0.15.0] — 2026-11-26

### Added
- `lazytools-code-bridge dispatch --project ID`: runs a projects task graph. The quota router places each task (switching engine when the routed one is at its slot limit), every task works in its own local clone started from its dependencies' accepted commits, the dispatcher commits finished work outside the engine's read-only `.git` sandbox (never staging tool litter), accepts a task only with a new commit and a clean checkout, publishes the branch back to the source repository as a fast-forward, retries engine crashes once, cancels jobs past `--lease-minutes`, and surfaces pending approval tickets as `approval <task> <ticket>` events (#398, #400, #403).
- `lazytools-code-bridge wait-any --all-active --loop --follow`: one event stream for the orchestrator, including jobs started later (#402).
- `lazytools-code-bridge watch`: `review <head> clean|findings` (only from the review bot), `conflict`, `ready` (bot clean, checks and statuses green, mergeable) and optional `--request-review TEXT` (#400).
- `lazytools-code-bridge capabilities [QUERY]` and `docs/CAPABILITIES.md`, a catalog of every capability derived from code, guarded by tests for code-bridge subcommands and MCP providers (#401).
- `LAZYTOOLS_CODE_EXTRA_ROOTS`: extra confinement roots for the code tools and the bridge `--root` check (#400).

### Changed
- `web_*` MCP tools are classified as writes when they use the production cache, honouring the configured `web_cache_db` override (#394).
- Claude Code jobs launched by the bridge never add AI attribution to commits or PRs (#396).
- A local job that ends with uncommitted work gets one continuation turn to commit; if work remains it ends `done` with a visible warning, keeping its report (#397).

### Fixed
- `apply --land` accepts a job already applied in a previous worktree (#390).
- Cloud landing commits carry the report summary or the explicit `--title` instead of UI text (#392).

## [0.14.3] — 2026-11-25

### Fixed
- Job metadata (and so publication receipts) record the model the engine reports when the job was launched without `--model`; an explicit `--model` is kept (#385).
- `run --where cloud` accepts `--session` and `--detach` with a warning instead of refusing the launch (#386).

## [0.14.2] — 2026-11-25

### Fixed
- `cloud-preflight probe` maps distribution names to import names (python-docx, pywin32, google-api-python-client) instead of reporting them unavailable (#381).
- `cloud-sync` reports a missing checkout folder instead of "not a valid branch name" for old cloud jobs (#382).
- Governed runner provisions the coder hand in its isolated registry, so routine writer steps no longer stall on hand tickets (#378); the writer prompt keeps scratch files outside the checkout (#380).

### Added
- `tools/install_job_envs.py`: install a release tag only into idle InvestmentCommittee job envs, fail-closed on unreadable process paths, with a `pip freeze` backup, `pip check` and import smoke (#379).

## [0.14.1] — 2026-11-25

### Changed
- Cloud brief text gate removed: briefs are no longer scanned for gated words (English-only regexes that blocked harmless wording and missed other languages); cloud results reach the repository only through local landing, which keeps its checks. `--approve-cloud` removed (#375).
- Cloud preflight is advisory: a missing or stale manifest warns and the submit proceeds; probe results are recorded as `reported_by`, and the preflight cache is gone (#376).

### Fixed
- Publication: `push_failed` can be retried with `--retry-ticket`; PR read-back retries transient `gh pr view` errors within its 30 s window (#376).
- `approver-credential init` validates an existing credential; `init --replace` rotates it and revokes every superseded owner credential (#376).

## [0.14.0] — 2026-11-25

### Changed (breaking)
- The code bridge's `routine-auto` approval rules are replaced by a LazyBridge 1.10 coder card hand: the owner provisions it once per registry, each local writer job gets narrower copies scoped to its worktree and private temp directory, revoked when the job ends. Actions with effects outside the task (push, network installs, writes or deletions outside the worktree, sensitive files, other repositories) still file a ticket; card uses appear in `status` and `result` (#373).

### Added
- `cloud-preflight probe [--repo|--all]`: Codex cloud preflight manifests written from probe evidence (network, Python, imports, sibling repositories), refreshed after 14 days (#369); the LazyTools environment manifest (#371).
- Per-test timeout (300 s) in the test configuration (#372).

### Fixed
- Governed runner: verdicts given as the final fenced JSON block are read; review briefs include the head SHA and diff; an attempt that ran out of continuations after committing is checked instead of failed; check timeouts persist across commands (#370).

## [0.13.0] — 2026-11-25

### Changed (breaking)
- Requires LazyBridge `>=1.10.0,<2.0`: typed approval decisions are authenticated with credentials. Run `lazytools-code-bridge approver-credential init` once to create the owner credential (stored in a user-only file, never in job environments), and `approver-credential provision-automatic` to enable automatic Projects approvals. `approve`/`reject` of typed tickets use the owner credential (#366).

### Fixed
- Publish: bounded PR head read-back; a stale read followed by a timeout keeps the observed mismatch, and `--retry-ticket` also accepts `pr_head_unavailable` (#363).
- Governed runner: checks equal to the CI gate with per-check timeouts, update of an existing draft PR with a new receipt, rework from an operator-supplied failure, WIP snapshot before recovery (#362).
- Deterministic Retry-After test for cloud jobs (#366).

## [0.12.1] — 2026-11-25

### Fixed
- Operator-directed routing (explicit engine, including `--review-of`) no longer refuses when quota telemetry is unreadable: it records a `telemetry_unreadable` warning; stale readings are labelled `telemetry_stale`; an applicable window at its ceiling still blocks whatever the reading's age (D203, #357).
- Governed runner: checks run in a fresh detached worktree of the candidate SHA with a scrubbed environment and process-tree timeouts; `--spec` attachments; `review` and `rework` continuations with same-session re-reviews; `recover` after failed attempts; the runner runs on the installed LazyBridge (#356).
- Governed runner: failed review/writer launches before a job exists are settled so the task can continue (#358).
- Governed runner: the isolated quota cache is seeded from the read-only global cache before routed launches (#359).

## [0.12.0] — 2026-11-24

### Added
- Guarded draft PR publication for accepted reviews through `lazytools-code-bridge publish`, with one-time typed approvals bound to the reviewed commit and signed publication or refusal receipts (#351).
- CLI and optional live receipt verification through `verify-receipt`, plus read-only projects MCP tools `receipts_get` and `receipts_verify` (#351).
- `tools/governed_task.py` runs a real task on the unified flow (queue, writer, independent review, publication ticket, receipt) and appends a usefulness-trial ledger row; `tools/receipt_live_demo.py` runs the end-to-end receipt demo (#353).

### Changed
- Requires `lazybridge[receipt]>=1.9.2`.

### Fixed
- Local Claude launches bind to the Projects provider claim (#353).

## [0.11.1] — 2026-11-24

### Fixed
- The code bridge launch and the MCP code-tool authorization treat a budget-only LazyBridge policy context (tree budget, no policy; possible since LazyBridge 1.9.1) as no policy instead of failing with an `AttributeError` on `delegable_grants`.

## [0.11.0] — 2026-11-24

### Added
- Task service and approval tools on the projects store: `tasks_next_ready`, `tasks_claim`, `tasks_complete`, `approvals_pending`, `approvals_decide`, with typed tickets from the LazyBridge approval registry (#342).
- Task queue ready-wait metrics (`queue_metrics`) and route quarantine (#343).
- Cloud preflight before Codex Cloud submission (#341).

### Changed
- The code bridge resolves permissions through the LazyBridge core policy (profiles, grants, no-widen) and uses the single typed approval registry; review jobs run with the read profile (#344).
- The MCP code tools (ask, review, write) resolve permissions through the core policy; governed write approvals go through the shared typed registry, and each call records the policy revision, digest and launch mode (#346).
- Requires `lazybridge>=1.9.0`.

### Fixed
- Bridge jobs with a custom `--db` use a sibling approval registry, or the one given by `--registry-db`, instead of the production projects store (D191, #345).
- The cloud wait retry test is deterministic (D187, #347).

## [0.10.13] — 2026-11-21

### Added
- Optional read-only `codemap` tools (`codemap_search`, `codemap_map`) backed by the RepoMap CLI: issue text to candidate files, confined to the code root, cache kept outside repositories; research note in `docs/research/repomap-benchmark.md` (#327).
- An importable MCP provider catalog now supplies functional grouping, origin labels, descriptions, ordering, and per-tool read/write access metadata for every registered provider.
- Portfolio tree validation and save now infer a missing reference currency when every instrument resolves to the same currency, and report the inferred value.
- The MCP stdio server pre-imports optional scientific and market-data provider modules on its main thread, preventing the first data-hub call from hanging during a worker-thread import.
- MCP client tools expose the server's MCP annotations through a stable ``Tool.annotations`` dict (and ``Tool.metadata["annotations"]`` when supported), allowing consumers to classify read-only and destructive tools.

### Fixed
- The Studio provider sends the secret caller token header (`X-LazyStudio-Caller-Token`, from `LAZYSTUDIO_CALLER_TOKEN`) on nested published-tool calls, so a callback into the same Studio runs re-entrantly instead of queueing behind its caller (#321).
- MCP Studio tool results report a stuck nested run explicitly instead of a bare timeout (#323).
- The `lazytools-mcp` server now emits MCP tool annotations derived from catalog access metadata, so read-only clients can discover read tools while write tools are explicitly marked destructive.
- MCP catalog access metadata now follows provider write gates, including all projects writers; stateless portfolio optimizer computations and disposable web-cache reads remain classified as read access.
- `ecosystem-released` handles private manifest components from one list (`PRIVATE_COMPONENTS`: lazyfin, lazyceo): they are left out of the credential-less install, installed only in the scoped `ECOSYSTEM_PAT` step and skipped by the Release-wheel check. The job had failed since lazyceo joined the manifest (clone without credentials, no public Release).

## [0.10.12] — 2026-11-20

### Added
- Code bridge `wait-any` and machine-readable job ids (#304).
- Code bridge review approval profile (#305).
- Agent factory MVP: `studio` MCP provider for published Studio agents (#300).
- Bundled `agent-operations` skill (`src/lazytools/skills/agent_operations/`: `SKILL.md` + `references/*.md`): a general, portable guide for an assistant that leads coding agents through the code bridge (detached jobs, approvals, `--where cloud`), quota-aware routing and `--review-of`, the projects layer (contracts, Gantt, `close-task`) and twenty operating lessons. `python -m lazytools.skills.agent_operations install` copies it into Claude Code / Codex skill folders; `lazytools.skills.packaged_skills()` / `build_packaged_skill("agent-operations")` register it as a documentation skill. A test parses every CLI command in the skill against the real argparse definitions and checks it for private or domain-specific data. (#241)
- Code bridge `run` (local) fetches the branch's upstream before launching and warns on stderr with the number of commits behind; `--require-fresh` refuses the launch, `--no-freshness-check` skips it (#271).
- Code bridge Claude cloud: a routine entry may declare `model`, and `run --where cloud --engine claude --model M` fires the single routine that declares `M` (zero or several matches are refused with the configured routines and their models; `--routine` still wins). New `lazytools-code-bridge cloud-setup claude --check` verifies the routine setup locally (config, token variables, a model per routine) without a network call or printing token values (#260).
- Optimizer and regime tool output fixes from the round-4 live test: `portfolio_optimizer_run` now returns `sharpe_ratio_annualized` ((expected return - risk-free rate) / volatility, computed from its own outputs; risk-free rate 0 unless given, reported as `risk_free_rate_annual_used`) and lists every requested instrument in `target_weights` (weight 0.0 when the solver drops it). `regime_init_db` returns a `store` label instead of the local database path. `regime_get_summary` labels the per-regime dispersion `variance` (lazystats reports a per-period variance, not annualised) and appends a units note.

### Changed
- Routing: GPT-6.2 Sol/Astra and Fable 5.2 as tier models (#308).
- Code bridge: a `task` on an unmapped repository falls back to a local run instead of failing (#302).
- Code bridge: the top-level `root` setting is read by a new `load_workspace()` / `WorkspaceConfig` instead of living on `ConcurrencyConfig`; root precedence and behaviour are unchanged (#270).

### Fixed
- Code bridge cloud polling is resilient and wait-any events are accurate (#307); the real Codex CLI 429 text is recognised as rate limiting (#310).
- Code bridge detached jobs run with a hidden console, so child commands open no windows (#309).
- Cloud landing never commits bridge artifacts (#306).

## [0.10.11] — 2026-11-15

### Added
- Projects MCP: `projects_complete_todo` closes todo tasks without an acceptance contract after in-person verification, with a required summary (core and full profiles, write access) (#297).

### Fixed
- Count council quorum only for votes aligned on the current motion and expose the winning motion in the result.
- Bound council debates with a total routed-exchange budget and run a closing vote when free debate ends without quorum.
- Code bridge landing calls the Claude-only `job_diff` hook through `getattr` and refuses engines without it; restores the mypy gate on main (#298).

## [0.10.10] — 2026-11-15

### Added
- Code bridge Navigator adds a merge-readiness navigation loop, an autonomy metric, and a `watch` command for streaming job and PR transitions (#275, #276, #277).
- Bundle the WizengAImot multi-provider council as an installable Claude Code agent skill, with setup documentation and packaging coverage (#293).
- Projects Gantt queries can filter tasks by project ID (#288).

### Changed
- Code bridge cloud submissions are serialized with a configurable minimum interval and retry immediately failed submissions with backoff (#264).
- Code bridge Claude routines can be selected by model, and `cloud-setup claude --check` validates local routine configuration without a network call (#272).
- Code bridge uses the configured default root, reports a plain error outside it, emits brief diagnostics on stderr before the job ID, and derives cleaner PR titles while preserving `snake_case` (#267, #268, #287).
- Cancelling a cloud job now stops its provider task, and every cloud job returns a transport-only report that is stripped before a branch or PR is published (#284, #292).
- Update the release train to market-data-hub v0.3.29, LazyStats v0.3.12, LazyPortfolio v0.2.12, and LazyRay v0.2.12 (#285).
- `check_pins` now detects stale pins in installer manifests, nested projects, and every supported Git URL form while treating templated CI refs as warnings (#294).

### Fixed
- Code bridge produces real PR titles, restricts the brief gate to imperative instructions, lands ignored paths robustly, and refuses a cloud base branch missing from `origin` (#256, #262).
- Code bridge landing supports file-to-directory replacements and is covered for deletes and edited renames (#269, #274).
- Code bridge watch events sort by parsed UTC instants instead of timestamp text (#278).
- Code bridge tests no longer require `pytest-asyncio`; the suite is hermetic on Windows, quoted reviewer executable paths work, and its fake Codex binary is copied only once per session (#273, #281).
- Blank MCP server environment values now fall back to safe defaults instead of crashing or broadening the HTTP bind address (#291).

## [0.10.9] — 2026-11-13

### Changed
- Projects MCP: `projects_open_contract` is in the core profile, so sessions can open the contracts that `projects_close_task` requires (#253).
- Code bridge: transient poll errors (429, 5xx, timeouts) never fail a cloud job; exponential backoff honouring Retry-After, jitter and a shared per-account poll clock; `resync` recovers jobs failed by an earlier poll error (#254, #255).

## [0.10.8] — 2026-11-13

### Added
- Code bridge `cloud-stop`: really stops Codex Cloud tasks (cancel + status confirmation, paginated `codex cloud list`) and asks Claude cloud sessions to stop through the Claude Code CLI; jobs stay tracked until a stop is confirmed (#251).
- MCP connector and LazyTools MCP server support the official MCP Python SDK 2.x as well as 1.x; the `mcp` extra now allows `mcp>=1.0,<3` (#250).

## [0.10.7] — 2026-11-13

### Added
- Bundle an installable LazyTools skill for Claude Code and Codex, covering MCP, the async code bridge and projects.
- `lazytools.projects.closure.close_task_with_evidence`: close a contract-backed Gantt task in one call (claim verification, record checks and review, accept, close the board slot). Every contract `required_check` must be covered, every check must pass, and a required review must be present and attributed (`review_by`); the worker (the task's claim owner, or `worker` for an unclaimed task), `review_by` and the acceptor (`reviewer`) must be three different identities, and the worker is recorded on the verification. All of this is checked before anything is written. A required review reported as `REVIEW NOT PERFORMED (reason)` is recorded, blocks the verification and leaves the task open, flagged to the owner with a project note. A failure after the claim moves the verification to `rework`/`blocked` (retried on a fresh read; forced to `blocked` if every attempt is contested), never leaving it `pending`/`running`. An already-done task is a no-op, and an accepted-but-unclosed verification is reused only when the current call's evidence passes. `projects_close_task` is on `UNSAFE_TOOL_PATTERNS`, so `expand_tools(..., read_only=True)` drops it. Exposed as the `lazytools-projects close-task` CLI (`--check 'COMMAND=pass|fail[:DETAIL]'`, repeatable) and the write-gated `projects_close_task` MCP tool (core profile).
- Code bridge cloud dispatch: `lazytools-code-bridge run --where cloud --allow-cloud --engine codex --cwd <repo> --task @brief.md [--branch B]` submits the brief to Codex Cloud (`codex cloud exec --env <id> --branch <b>`) so the job uses no local resources. Env ids come from `[cloud.codex.envs]` in `code-bridge.toml` (key = remote `owner/name`); a missing mapping is refused with instructions. `status`/`wait`/`result` poll `codex cloud status`, `result` adds a `codex cloud diff` summary, and the new `apply <job>` runs `codex cloud apply` in a fresh git worktree/branch and never pushes. Cloud jobs have their own limit (`[cloud] concurrency`, default 4) and never take a local engine slot. Claude cloud routines are a documented, unimplemented extension point. Because a cloud agent's commands cannot be gated one by one, `--allow-cloud` is required and cloud results reach the repository only through the checked local landing step; `apply` refuses a branch that moved since submit unless `--rebase`; job ids must be hex or a UUID; briefs and provider diagnostics are redacted before they are stored or printed; a status poll that keeps failing or returns unreadable output marks the job failed after 5 tries.
- Code bridge Claude cloud: `run --where cloud --engine claude` runs `claude --cloud` from a checkout of the requested branch (a temporary worktree when needed) after checking the branch is on `origin` at the same commit (the bridge never pushes), and records the session id/URL. `--routine NAME` fires a claude.ai routine (`POST /v1/claude_code/routines/{id}/fire`, token read from the env var named by `[cloud.claude.routines.NAME] token_env`; a literal token in the config is refused). Claude has no status API, so `status` says `submitted (no status API): open <url>` until a new `claude/...` branch appears on `origin`; `result` summarises that branch's diff and `apply` checks it out in a new worktree/branch without pushing (`--source` picks another candidate). Same safety rules as Codex cloud jobs. New guide `docs/code-bridge-cloud-setup.md` for both engines, and a bundled agent skill (`lazytools.skills.agent_skills`, `lazytools-code-bridge setup-skill [--install]`) that walks an assistant through the setup.

- Code bridge cloud parity (builds on cloud dispatch and Claude cloud): cloud agents are used like local ones, with no hand-offs. `run --where cloud --pr N` works on PR N's head branch and `--open-pr` records a new branch + PR; `apply <job> --land` commits, pushes (fast-forward only, never forced) and updates the recorded PR or opens one with `gh`, or verifies and records the branch a Claude cloud session pushed, storing `pushed_sha` / `pr_url`; a moved base is refused unless `--rebase-ok`. `run --land` makes `wait` land the job, and the new `cloud-sync` reconciles every live cloud job (poll, land, post reviews, mark failures with the provider's reason) for schedulers. `run --where cloud --review-of <job>` runs the opposite engine on the pushed branch and posts one `<!-- independent-review v1 -->` PR comment (`author:`, `reviewer:`, `verdict:`, `head:`). `--where auto` / `[cloud] default_where` / `[cloud] busy_windows` place a job in the cloud inside a production window or when no local slot is free (`route --where auto` explains the decision). Claude cloud runs `--model` from `[cloud.claude.models]` (default `claude-sonnet-5-5`); Codex Cloud keeps its environment's model. `cloud-envs` lists Codex Cloud environments with their repo and the Claude cloud environment(s). Optional per-provider limits `[cloud.codex] concurrency` / `[cloud.claude] concurrency`. New `lazytools-mcp code_bridge --allow-unsafe` provider: `code_bridge_submit` / `_status` / `_result`.

### Fixed
- `MCP.http` with custom headers on SDK 2 sets `follow_redirects` on its HTTP client, matching the SDK 2.0 default client. A bare `httpx2.AsyncClient` leaves that off, so an `Authorization` header broke endpoints that answer a trailing-slash URL with 307. Later 2.x releases also follow that redirect inside the transport.

### Changed
- The `[mcp]` extra now accepts the official MCP Python SDK 1.x and 2.x (`mcp>=1.0,<3`). The connector's stdio and Streamable HTTP transports use `mcp.Client(stdio_client(...))` on 2.x (2.0.0 does not accept a bare `StdioServerParameters`; that shorthand arrived in 2.1) and `ClientSession` with `stdio_client` / `streamablehttp_client` on 1.x; tool schemas and structured results are read under either spelling (`input_schema` / `inputSchema`, `structured_content` / `structuredContent`). `MCP.stdio(...)`, `MCP.http(...)`, and `ToolProvider` / `as_tools()` are unchanged. The LazyTools MCP server registers low-level handlers in the shape each SDK expects (constructor `on_list_tools` / `on_call_tool` on 2.x, decorators on 1.x) and still returns tool failures as `isError` results. CI runs the suite on both majors.
- Strict Anthropic/OpenAI tier pairing: the `thinking` ladder drops its Astra-only rung and the `critical` ladder pairs Opus with `gpt-6.1-sol` (Astra only ever pairs with Fable, which is explicit-only). An explicit model naming the other provider's tier is translated, not rejected: `--engine codex --model opus` runs `gpt-6.1-sol`, `--engine claude --model gpt-6.1-terra` runs `claude-sonnet-5-5` (`routing.policy.translate_model`, a local mirror of `lazybridge.model_tiers` with a parity test).

### Changed
- Model tiers follow the one-to-one Anthropic/OpenAI ladder (Haiku/Luna, Sonnet/Terra 6.1, Opus/Sol 6.1, Fable/Astra): the `writing` ladder's first rung pairs `claude-sonnet-5-5` with `gpt-6.1-terra` (was `gpt-6.1-sol`); `gpt-6.1-terra` is an accepted Codex model. It has no `_API_PRICE_RANK` entry (list price unverified), so it never wins the price tie-break.

## [0.10.6] — 2026-10-30

### Fixed
- Make the Claude Bash gate fail closed: unknown commands and ambiguous shell
  syntax ask for approval. Add a packaged, strictly parsed read-only capability
  allow-list, validate every pipeline stage, and show the matched rule or closed
  fallback in tickets. Preserve routine-auto validators and session scoping.
- Harden the Claude Bash gate after independent review: the push session grant
  covers only unquoted `git push origin <job branch>` (quote-split `ma"i"n` and
  other remotes ask); `gh pr create` is granted only with an allow-list of flags
  (no `--body-file`/`-F`/`--repo`/`--web`); Write/Edit under `.git/` or on
  `.gitattributes`/`.gitmodules`/`.gitconfig` ask; `git fetch` is no longer a
  read-only capability; read tools refuse absolute/`..` paths, credential names,
  `rg --hidden/--no-ignore` and `git grep --no-index`; stdin-blocking reads and
  `gh pr checks --watch` ask.
- Close the second review of the Claude Bash gate: `gh --jq/-q/--template/-t`
  (which can print the process environment) are removed from every read-only
  `gh` shape, the Codex `readonly_gh_query` table and routine-auto; allow-listed
  git commands ask on pathspec wildcards/magic (`".e*"`, `":(top).env"`);
  `git remote -v` asks; Write/Edit also ask on `.claude/**`, `.mcp.json`,
  `.husky/**`, `.env*`, `.vscode/settings.json`, shell rc files and paths outside
  the job; the credential-name list gains SSH/Postgres/Terraform/PKCS/kube/docker
  names and `.bak` copies.

## [0.10.5] — 2026-10-30

### Added
- `lazytools-ecosystem-sync check`: deterministic daily Git/GitHub, worktree,
  release/runtime audit and disk inspection that writes dated Markdown/JSON
  realignment plans with `auto_safe`, `session` and `owner` actions. Fetch is
  optional; all proposed realignment commands remain unapplied.

- Code bridge R12: checkpoint committed/pushed progress after a durable turn
  timeout and resume the same thread, up to `--max-continuations` (default 3).
  Add `partial`, per-turn commit/ref history in status/results, waiting across
  continuations, and `--max-wall` alongside the per-turn `--timeout`.
- Code bridge R13: enable an audited `routine-auto` TieredGate tier by default,
  backed by a packaged, extensible TOML allow-list. Configure scratch roots and
  Python paths in `[routine_auto]`, or opt out with `--no-routine-auto`.
  Record consumed tickets with `approved_by` and matched rule ids; reject
  compound commands, unsafe flags and output paths outside the scratch root.

### Fixed
- Code bridge second security review (#220): reject Unicode whitespace/control
  characters before normalisation, Windows dot/space/8.3 path aliases, additional
  credential files and `.git` staging, and API reads without a known origin.
  Require exact basetemp job ownership and disallow leading-hyphen branch suffixes;
  exercise the 10-continuation limit.
- Code bridge security review (#220): replace unrestricted pytest arguments
  with a strict flag/test-root allow-list; require fresh or job-owned basetemp
  and protect bridge state; restrict staging, branches and GitHub repo scope.
  Require capability validators on all rules, reject unknown config keys and
  malformed extension files, and log/display routine tier status and counts.
- Attribute continuation progress only to HEAD commits or the job's own
  origin branch, cap continuations at 10, move Git probes off the event loop,
  verify owned subprocess termination, drain callbacks and sweep late tickets
  before resuming. Detect dead checkpoint owners without detached pid files.
- MCP session listings default to the 50 most recently updated aliases (hard cap
  200), support `since_days`, and return `sessions`, `total` and `returned` while
  preserving repository and engine filters.
- MCP JSON results recursively replace non-finite floats (including NumPy values)
  and pandas NA with `null`, and enforce strict JSON serialization.
- Project MCP review, deadline and task scheduling tools require explicit UTC
  offsets and reject naive timestamps, including date-only midnight values, with
  field-specific guidance. Internal deadline parsing keeps its UTC default.

## [0.10.4] — 2026-10-19

Release set `ecosystem-2026.10.6`.

### Added
- Projects: atomic contract gate (#208). `contracts.open_task_contract` stamps
  `contract_id` on the board task in a board CAS and refuses a task that is not on the
  board; `complete_todo_without_verification` refuses a marked task inside its own CAS;
  a plan reinstall preserves the markers. Backfill for existing contracts:
  `python -m lazytools.projects.contract_markers --store-db <db> [--apply]`.
- Projects: `close_accepted_task` closes a todo/claimed board task after its matching
  contract's verification is accepted, recording completion and an audit event in one
  board CAS with retries, then touching project progress. Exposed as
  `projects_close_accepted_task` in the full, write-enabled MCP profile; refuses
  missing/mismatched contracts, unaccepted or superseded verifications, reused
  closure verifications after reopening, non-open projects, malformed boards and
  already closed tasks. Legacy contracts without a marker are directed to backfill.
  A post-write verification fence compensates for acceptance invalidated during
  closure, restoring the unchanged task with an audited rollback before progress
  or closure hooks run; concurrent task changes are preserved for reconciliation.
- MCP `web` provider: opt-in interactive cache isolation. With `LAZYTOOLS_WEB_CACHE_DB` set
  (a path, `default` = `~/.lazytools/web_cache.sqlite`, or `none`), `web_search`, `web_crawl`
  and `web_crawl_many` write to a separate disposable SQLite cache while `LAZYCRAWLER_NEWS_DB`
  is opened read-only (`mode=ro`) and merged into the read tools (`search_cached`, `get_page`,
  `get_session_pages`, `get_crawl_graph`, `get_cache_stats`). A cache path equal to the
  production DB or under `C:\ProgramData\InvestmentCommittee` raises `WebCachePathError`.
  Unset, behaviour is unchanged (production agents keep writing to `news.db`).


## [0.10.3] — 2026-10-18

Release train `ecosystem-2026.10.3`.

### Added
- Code bridge brief check (#205): `run` checks every brief before launch (section headings in
  English or Italian, absolute paths outside `--cwd` for Claude jobs, quoting that raises
  approval tickets, persona lines, very short briefs) and prints the findings on stderr; stdout
  is unchanged. `--strict` refuses a brief with errors (exit 2) before any job record exists;
  `--no-brief-check` skips it. `--review-of`, `--tier` and `--detach` jobs are checked once.
- Code bridge engine concurrency limit (#204): at most N live jobs per engine, machine-wide,
  configured under `[concurrency]` in `~/.lazytools/code-bridge.toml` (defaults: codex = 1,
  claude = unlimited). A launch at the limit is refused and `--tier` routing excludes the busy
  engine. Slots of dead jobs are reclaimed under an OS lock, after their job is marked
  `interrupted` and its open tickets are closed.
- Code bridge structural approvals (#204): `BridgeGate` classifies the whole command before the
  stock rules. Read-only `gh pr view|checks|diff`, `gh run view|list` and `gh api` GET queries are
  allowed, bare or wrapped in `powershell.exe -Command`; `git add` / `git commit` get a session
  grant over an exact flag allow-list. Empty arguments and nested quotes always ask. Push, merge,
  reset and delete still ask.
- Code bridge per-job temp dir (`<temp>\lazytools-bridge\<job_id>`): the only extra writable root
  for Codex and a file root for Claude, removed at the end. Unsafe temp bases (drive or share
  roots, Windows, ProgramData, the profile root, ancestors of the cwd) add no root.
- `tools/check_pins.py` (#199–#201): any ecosystem repo can check in CI that its `pyproject.toml`,
  `requirements*.txt` and workflows pin siblings exactly as `ecosystem/compatibility.toml` says,
  or all of them as the candidate set on the `train/next` branch.
- The manifest now lists DataSpace (`lazydataspace` v0.1.0), pinned by four siblings.

### Changed
- Manifest `ecosystem-2026.10.1` and `ecosystem-2026.10.2` (#202, #203): lazybridge 1.8.2,
  market-data-hub v0.2.1, lazycrawler v0.19.6, lazystats v0.3.1, lazyportfolio v0.2.1,
  lazyray v0.2.1; the `web` extra pins lazycrawler `v0.19.6`.

## [0.10.2] — 2026-10-15

### Added
- `lazytools-code-bridge prune-sessions`: delete old transcripts of automated Claude Code
  (`sdk-py`) and Codex (`lazybridge`) sessions; dry run by default, keeps a person's own,
  unreadable, recent and aliased sessions (#195, #196).

### Changed
- Routing: the `basic` tier uses Luna 6 / Haiku 5.5 (#191).
- Requires `lazybridge>=1.8.1`; the `web` extra pins lazycrawler `v0.19.5` (ecosystem-2026.10).

### Documentation
- Connectors table lists Treasury Fiscal Data, CFTC COT and ALFRED; the CFTC Legacy tool is
  described as the full Legacy report (#193, #194).

## [0.10.1] — 2026-10-09

### Added
- Code bridge `run --timeout SECONDS` (default 3600, finite and > 0), forwarded to detached children, the engine and the job metadata. Before, 3600 s was hard-coded, and 11 of 87 jobs on record had failed at exactly that limit.
- Code bridge `cancel JOB [--reason]`. It verifies the process is a code-bridge Python process and kills its tree; on POSIX it kills the whole process group only when the job leads its own session. It then marks the job `interrupted` and rejects the job's open approval tickets. It also works in the startup window right after `run --detach`, and it never overwrites a record that is already terminal.
- Workspace evidence on unfinished jobs (failed, interrupted, reclaimed): `workspace: HEAD unchanged; N uncommitted path(s)` or `HEAD a -> b (N commit(s) not reachable from start)`. It is stored as `workspace_at_end`, with `head_at_start` and `owns_process_group` recorded at launch. A failed start snapshot is reported as unavailable and never counted as history. "Whether it was committed is unknown" no longer requires a manual repo inspection.

## [0.10.0] — 2026-10-08

### Added
- **`lazytools.routing`** — LazyCEO's deterministic model router as a shared package: per-engine/per-model policy, tier catalogue (`default_tiers.toml`), `route()` (parity-tested against LazyCEO), `recommend()` with concurrent quota reads and a 120 s file cache.
- Code bridge: `route --tier` (dry run), `run --tier`, `--review-of` (opposite-engine review), `--needs images`, session pinning, `models [--probe-claude]` live audit; operator-directed admission for direct work.
- `engines` extra (`lazybridge[claude-code]`): the Claude Agent SDK that the bridge's Claude engine and Claude quota reading need. A clean install without it failed at the first Claude quota read.

### Changed
- Bridge tier launches admit the effective model's weekly bucket and its
  engine's short window after the weekly router pick, exclude refused engines
  and retry with the same constraints. Unrelated Fable/Codex model buckets do
  not gate the pick; explicit Fable overrides require their own weekly telemetry.
  Ceiling warnings include short windows without forecast data, and failures
  report applicable windows/reset times instead of suggesting a manual bypass.
  Image/session conflicts explain that images need Codex; errors do not suggest
  supplying an engine when it was already restricted.
- Quota reads run concurrently and retain failure causes without caching
  failures. Human errors avoid duplicate exclusions and give review/session
  guidance; engine-only launches enforce session pins, dead job PIDs no longer
  reserve quota, and explicit tier models infer and restrict the engine.
- Claude model probes disable MCP servers, settings and hooks; timeout cleanup
  kills the process tree and bounds every subsequent wait on Windows.
- Codex effort validation uses per-model capabilities in catalogues and bridge
  overrides. Both Luna models support `low` through `max`, without `ultra`;
  unknown model capabilities fall back to the engine's effort set.
- Bridge tier routing uses operator-directed admission for its direct work:
  autonomous-boundary and forecast breaches are informational, while absolute
  ceilings and telemetry failures still exclude engines. Forecast margins still
  rank choices, and human output shows forecasts and warning lines. Shared
  `route()`/`recommend()` default to autonomous admission for LazyCEO parity.

### Added
- **Bridge `models` command:** reads Codex App Server model/effort capabilities
  and audits the active catalogue and default policy. Optional `--probe-claude`
  uses one tool-free turn per catalogue model and `sonnet`/`opus` alias, reports
  the answering model and `unrecognized_model` warnings, and consumes a small
  amount of quota. Human and JSON output report every mismatch; exit 2 on
  mismatches or discovery/probe errors.
- **`lazytools.routing`** — shared deterministic tier router, model/effort policy,
  validated catalogue, and live quota adapter with per-engine timeouts and an
  atomic 120-second file cache. The packaged Claude Code catalogue can be
  replaced by `~/.lazytools/model_tiers.toml`.
- **Quota-aware code bridge:** `route --tier T` explains a dry-run choice and
  both engines' weekly/session quota; `run --tier T` launches that choice.
  Engine restrictions, explicit model/effort overrides, image capability,
  session engine pinning and consecutive-failure notices, opposite-engine
  reviews, and routing metadata are supported. `status`/`jobs` show the
  tier, model and effort. Detached launches retain the parent's decision.

## [0.9.0] — 2026-10-08

### Changed
- Requires `lazybridge>=1.8.0` (delegation hooks; `Store` no longer fails with
  "database is locked" when several bridge jobs open their database at once).
- Declares `tzdata`: `lazytools.projects` resolves IANA time zones (`UTC`
  included), and Windows — like minimal Linux containers — has no system zone
  database, so a clean install failed every schedule/Gantt call with
  `ZoneInfoNotFoundError`.

### Added
- **`lazytools.projects`** — LazyCEO's project management as a shared layer over
  the CEO's Store: records, plans, schedule/timeline, contracts and verifications,
  intake/promotion, task claims, quota telemetry (incl. Claude's five-hour session
  window), admission/brake, cost report incl. fleet aggregation. Per-project owner
  (`ceo` | `claude` | `shared`) and brake switch. Model-free Gantt as HTML and text.
  MCP provider `projects` (core profile by default, `LAZYTOOLS_PROJECTS_TOOLS=full`).
- **`lazytools-code-bridge`** — async delegation of coding work to Codex / Claude
  Code with approvals over a durable ticket queue; `run --detach` + `wait` so a job
  outlives its launcher; tickets show the real command and reason; web access for
  both engines.

## [0.8.1] — 2026-10-01

### Changed
- Requires `lazybridge>=1.6.2` (Codex transport hardening: diagnosable
  `CodexTransportError`, bounded child cleanup, per-loop engine locks).

### Added
- **Codex: `ultra` effort accepted, `gpt-6.1-sol` default.** `ultra` (maximum
  reasoning with automatic task delegation) joins the allowed Codex efforts on
  every per-call `effort` argument; Claude's set is unchanged (Claude Code has no
  `ultra`). The collaboration flow's `codex_model` default moves from `gpt-6-sol`
  to `gpt-6.1-sol` (the current Codex workhorse; `gpt-6-sol` stays selectable by
  passing it explicitly).
- **Per-call `model` / `effort` / `session_name` on every code tool.**
  `codex_code_review`, `codex_review_changes`, `codex_ask`,
  `claude_code_review`, `claude_ask`, `codex_write`, `claude_code_write` and
  the plain `codex()` / `claude_code()` tools take optional `model` and
  reasoning `effort` (default: the provider's own). `effort` is validated and a
  bad value raises a `ValueError` listing the allowed ones (Claude: `low`,
  `medium`, `high`, `xhigh`, `max`; Codex: `none`, `minimal`, `low`, `medium`,
  `high`, `xhigh`, `max`, `ultra`). `claude_ask` keeps `thinking` and gains `effort`.
  The seven engine-backed tools also take `session_name`: a renamable alias for
  a durable conversation, stored in LazyBridge's `SessionRegistry` (scope = the
  resolved repository). An unknown name opens a thread/session and binds it, a
  known name resumes it, an explicit `thread_id` / `session_id` wins and
  re-points the name. The reply header gains `session_name=`, and failures keep
  both the native handle and the name.
- **`code_sessions_list` / `_bind` / `_rename` / `_forget`** (`CodeSessionTools`,
  MCP provider `code_sessions`): inspect and manage those names. The list is
  read-only; the mutators are served only with `--allow-unsafe`.
- `LAZYTOOLS_CLAUDE_REVIEW_EFFORT`: sets the default
  effort of `claude_code_review` / `claude_ask` in the MCP server.
- **`polymarket_search_markets`** — full-text topic search for the
  Polymarket connector, via Gamma's undocumented-but-public
  `/public-search` (the endpoint polymarket.com's own search bar calls;
  verified live 2026-09-03). `polymarket_list_markets` cannot do this at
  all — `/markets` silently ignores any keyword or name-based category
  filter, so without this an agent with no web search of its own could
  only find a market it already had the exact slug for, or one popular
  enough to surface on a volume-sorted page. Results group by event, so a
  question asked across several horizons ("by Sept 4", "by Sept 11", ...
  "by Sept 30") comes back as one event carrying all of those markets
  together with each one's short `group_item_title`, rather than scattered
  rows a caller has to notice belong together.

### Changed
- **`codex_write` and `claude_code_write` now run on the LazyBridge engines**
  (`CodexEngine`, `ClaudeCodeEngine`) instead of a CLI subprocess. The gate is
  unchanged (`base_dir`, one-shot grants, the git rail, result shape). Behaviour
  that differs: Claude's `Write`/`Edit` are confined to the call's `cwd`; its
  `Bash` is still not path-confined and is now approved by an allow-list gate
  (`CodeWriteTools(claude_bash=False)` drops it); a Claude write is capped at 60
  turns and never retried; the model defaults to the engine's (`sonnet`) unless
  `model=` is given; the result text starts with a header line carrying the
  `session_id` / `thread_id` (and `session_name`); the Codex git-repo refusal is
  done by the tool, since the App Server has no `--skip-git-repo-check`.
- **Requires `lazybridge>=1.6.0`** (engine `session_alias=` / `SessionRegistry`).

### Removed
- **BREAKING: `codex_write` no longer takes `resume_last`.** `exec resume
  --last` was ambiguous whenever sessions shared a directory. Use
  `session_name=` or the `thread_id` from the previous reply. The plain
  `codex()` tool keeps `resume_last`. No shim. The write-mode CLI plumbing
  (`_WRITE_FLAGS`) is gone with it.

## [0.8.0] — 2026-08-29

### Added
- **Six new read-only connectors**, each a `ToolProvider` with its own
  surface-contract test and reference page:
  - **Polymarket** (`polymarket_*`) — public Gamma catalog + CLOB order
    book, keyless. `side` follows the vendor's own convention (buy reads
    the best bid, sell the best ask) and the order book is truncated
    worst-to-best: both verified against the live endpoint rather than
    assumed.
  - **GLEIF** (`gleif_*`) — legal-entity identifier lookup and the
    parent/child graph. A confirmed "no parent" is told apart from a
    nonexistent LEI by the shape of the 404 body, because the vendor
    answers both with the same status code.
  - **Manifold Markets** (`manifold_*`) — a second prediction-market feed
    beside Polymarket, with the pagination its list and search endpoints
    actually support.
  - **Treasury Fiscal Data** (`treasury_*`), **CFTC Commitments of
    Traders** (`cftc_positioning_*`) and **ALFRED** (`alfred_vintage`) —
    thin read-only wrappers over market-data-hub's readers, in the shape
    `econ_calendar`/`earnings_calendar` already use. The hub's ingestion
    job owns the data; these add no write surface at all.

  The three hub-backed wrappers keep `pandas` out of module scope
  (`TYPE_CHECKING` only, imported inside the row-serialising helper), so
  the modules stay importable — and the MCP surface contract stays
  checkable — where market-data-hub is not installed.

### Changed
- **The verified combination moves to current releases.** `lazytoolkit`
  `v0.7.0` → `v0.8.0`, `market-data-hub` `636b38a7` → `50e57e53` (the
  Treasury, CFTC COT and ALFRED sources, the global earnings calendar and
  two data-correctness fixes), and `lazyportfolio` `3f2d4cd4` → the
  revision whose `datacore` extra pins that same market-data-hub commit.
  Those two refs are coupled and must move together, or the released
  combination resolves two different refs for one package.
- The previous `[Unreleased]` promotion is folded into this release:
  `lazytoolkit` `v0.6.0` → `v0.7.0`, `lazyportfolio` → `3f2d4cd4`, and
  `lazybridge` `1.0.1` → `1.2.0`.
- **The `lazybridge` floor is raised to `>=1.2.0,<2.0`** (was `>=1.0.1`), in
  `pyproject.toml` and `[minimums]` alike. This is deliberately breaking: the
  InvestmentCommittee environments were found running a `lazybridge 1.0.2`
  installed from a local working-tree path — a version that does not exist on
  PyPI — and a floor that admitted it let an unreproducible build satisfy the
  dependency silently. Installs on `lazybridge < 1.2.0` now fail loudly
  instead.

## [0.7.0] — 2026-08-19

### Changed
- **The reviewers may now read the web too.** `claude_code_review` runs with
  `web=True` (the engine's own WebSearch/WebFetch) instead of the previous
  offline-by-design default, and both reviewer prompts (Codex's and
  Claude's) now permit web lookups — a review can legitimately need to check
  a CVE, whether an API is really deprecated, or a library's current
  documented behavior, and the offline default was costing real findings.
  Both prompts require web-sourced claims to be marked as such and kept out
  of the repo-verified findings list. `claude_reviewer(web=False)` restores
  the old behavior. Codex's reviewers were never gated in code here: its
  native web tool (`web__run`) is an account-level capability governed by
  `~/.codex/config.toml`, independent of role.

### Added
- The two `*_ask` consultants now carry the server's own **read-only
  LazyTools toolset** (`web`, `datahub`, `statistical`, `fin`,
  `econ_calendar` providers) as dynamic tools, built from the same factories
  and configuration the MCP server serves — replacing the web-only toolset.
  Handed over the engine channels (Codex `dynamicTools` / Claude in-process
  MCP), so no participant-side MCP registration or approval policy is
  involved: a Codex thread calling this server through its own `config.toml`
  MCP entry is rejected by `approval_policy="never"` before execution
  (observed live 2026-08-18), which is the path this bypasses.

### Fixed
- The consultant toolset built every provider write-enabled, which made
  `DataHubTools` decorate its READ tools' descriptions with a recovery path
  through `datahub_register_listing` / `datahub_ensure_*` — tools the
  consultant filter then strips, leaving the agents advertised tools they
  cannot call. Only `fin` (the one provider whose compute tools need it) is
  built write-enabled now. Found by Codex reviewing PR #122.
- The Claude review/consult agents ran with `CodingAgentConfig.reviewer()`,
  whose `preapprove_application_tools=False` plus the absent approval gate
  made the SDK fail-close **every** application tool — the read-only
  `git_diff`/`git_status` the reviewer is documented to have, and the entire
  toolset handed to `claude_ask`. They now run the default (pre-approving)
  profile; confinement is unchanged (`file_roots` is enforced by a
  `PreToolUse` hook regardless, and the engine grants no shell).
- The two `*_ask` consultants grew consulting-grade options the reviewers
  deliberately don't have. `codex_ask` and `claude_ask` now take per-call
  `model` and `effort` / `thinking` overrides (the env-var settings remain the
  defaults), and both consultant agents receive the LazyCrawler web tools
  (`web_search`, `web_crawl`, `get_page`, …) — built against the same news db
  and smart-mode model as the `web` provider, degrading to no web tools when
  `lazycrawler` is missing. `claude_ask` additionally runs with the engine's
  own `web=True` (WebSearch/WebFetch). The reviewers (`codex_code_review`,
  `claude_code_review`, `codex_review_changes`) are unchanged and stay
  offline: reading the web is not what a code review is for.
  `codex_consultant` / `claude_consultant` expose the same via `tools=` /
  `web=` factory parameters.
- Every install hint raised from source pointed at a **bare PyPI name**
  (`pip install 'lazytoolkit[telegram]'`). `lazytoolkit` is GitHub-only and
  the PyPI name is unregistered, so the command sent the reader at a name
  nobody owns — the dependency-confusion footgun this repo already treats as
  a distribution-model violation. Surfaced by the ETF daily-stats job, whose
  Telegram send failed during a venv rebuild and printed exactly that. All 19
  hints in `src/`, two `pyproject.toml` comments and the bare
  `pip install lazycrawler` in `WebTools` now use the
  `@ git+https://github.com/...` direct reference the docs already used.
  The guard existed but scanned only `README`/`docs`/`mkdocs.yml`; an
  `ImportError` hint reaches a user exactly like a doc line does, so
  `check_no_pypi_install_anywhere()` now also covers `src/`, `examples/`,
  `tools/` and `pyproject.toml`.

### Changed
- `pulse_state` (`STORE_DB`) is **no longer a required DB**. It holds
  LazyPulse's always-on `PulseAgent`/Telegram bot state, and a deployment
  that schedules its jobs externally runs no `PulseAgent` and has nothing to
  persist — so an unset `STORE_DB` is correct there, not a misconfiguration.
  Declared required it made `status()` report a missing required database
  forever, the permanent false alarm that teaches a reader to ignore the one
  signal the registry exists to give. `resolve_db("pulse_state")` now returns
  `None` instead of raising `RuntimeError`; `artifact_dbs()` is unaffected
  (it filters on the `_artifacts` suffix, not on `required`).

## [0.6.0] — 2026-08-18

### Added
- `lazytools.connectors.code_support.codex_reviewer` and the MCP provider
  `code_review`: Codex as the **engine of a LazyBridge agent**
  (`lazybridge.engines.codex.CodexEngine` over `codex app-server`, reusing the
  CLI's own login — no API key), pinned to a reviewer system prompt and served
  as a single `codex_code_review(task, repo_path, diff_ref, paths)` tool. An
  MCP host can now hand a code review of a local repository to Codex, which
  reads the files and runs `git` itself. Read-only by construction
  (`CodexPolicy`'s `sandbox="read-only"` / `approval_policy="never"`, so it
  reports but never patches and no approval prompt can block the
  non-interactive transport) and confined: `repo_path` must resolve inside
  `code_root` / `LAZYTOOLS_CODE_ROOT` (default: the server's cwd). Opt-in like
  the other agent providers (`--allow-unsafe`) because each call spends a real
  model turn, and skipped entirely when the `codex` CLI can't be located.
  Model / effort / per-review timeout via `LAZYTOOLS_CODE_REVIEW_MODEL`,
  `LAZYTOOLS_CODE_REVIEW_EFFORT`, `LAZYTOOLS_CODE_REVIEW_TIMEOUT` (900 s).
  See `docs/code-support/codex.md` and `docs/mcp-server.md`.
  Every entry of `paths` is confined to `repo_path` too — read-only stops
  writes, not reads elsewhere on the host — and the reviewer prompt forbids
  reading outside the working directory (an instruction, not a sandbox: the
  free-text `task` cannot be checked structurally).
- Both tools run on a **durable Codex thread** and report `thread_id=<repo>#<id>`
  in their reply header; passing it back continues that conversation instead of
  starting cold, so a follow-up does not re-read the repository (measured live:
  141 s for the review, 10.6 s for the follow-up on its thread). Requires
  LazyBridge's `CodexEngine(persist_thread=...)`. The handle names its
  repository and is refused against a different one — path confinement says
  nothing about a thread, so a mis-pasted id would otherwise splice another
  repository's transcript into the answer.
- **The same surface on Claude Code**: `claude_reviewer` / `claude_consultant`
  (`lazytools.connectors.code_support`) and the MCP provider `claude_review`,
  serving `claude_code_review` and `claude_ask` — identical arguments and the
  identical durable-handle protocol (`session_id=<repo>#<id>`) as their Codex
  twins, on `ClaudeCodeEngine`, so one diff can be given to both and the
  answers compared. Verified live: a session resumed from a *different process*
  still knew what it had read (21 s first call, 9 s follow-up). Two differences
  are forced by the runtime — the engine grants `Read`/`Glob`/`Grep` and **no
  shell**, so read-only `git_diff`/`git_status` are supplied as ordinary tools;
  and the Agent SDK has no `review/start`, so there is no counterpart to
  `codex_review_changes`. Registered as its own provider so a missing CLI on
  one side cannot take the other's tools down.
- `lazytools.connectors.code_support.codex_native_reviewer` — the third tool,
  `codex_review_changes(repo_path, scope, ref)`: Codex' **own** review harness
  through the App Server's `review/start`, with a typed target
  (`uncommitted` / `branch` + ref / `commit` + ref) instead of a prompt. No
  instructions are sent — the target is the instruction — so it cannot be
  steered; that is the trade for its findings being Codex' own, severity-tagged
  with file:line. Verified against codex-cli 0.148.0 on a repo with a planted
  defect: all three targets find and rank it. Runs inline on a durable thread,
  so the `thread_id` it returns can be handed to `codex_ask` to interrogate the
  findings without re-running the review. Detached delivery is deliberately not
  wired: it completes on a different thread and raises an approval request the
  parent never sees.
- `lazytools.connectors.code_support.codex_consultant` — the second tool,
  `codex_ask(question, repo_path, thread_id)`: same engine and confinement,
  but instructed as a design partner rather than a reviewer (separate verified
  from inferred; "I don't know, here is the experiment" beats a guess). The
  reviewer prompt answers a design question with a findings list, which is why
  this is a separate surface rather than a phrasing convention.
- `lazytools.skills.council`: `WizengAImot`, a spontaneous multi-agent
  council built on LazyBridge `AgentPool`. Members research and open in
  parallel, then debate freely — routing to whoever should speak next,
  revising positions, and casting structured votes — until the moderator
  confirms quorum and closes. Includes `standard_council()` (four-member,
  multi-provider) and `deepseek_claude_news_council()` (DeepSeek + Claude
  Code subscription preset sharing a LazyCrawler news database), plus
  optional `knowledge()` grounding (static text or BM25 skill mode). A
  `reasoning` parameter controls extended-thinking effort throughout:
  a bool on `WizengAImot`'s default moderator/synthesiser and on
  `standard_council()`'s members; a graduated `"low"`–`"max"` level on
  `deepseek_claude_news_council()`'s debater/moderator/synthesiser (its
  two fast analysts stay reasoning-disabled by design). Debater and
  moderator memory now runs `Memory(strategy="summary", ...)`, compressing
  the free-form debate as it runs so a long discussion can't push the
  final synthesis call past the model's context window; the summarizer
  defaults to a cheap, non-reasoning DeepSeek agent and is overridable
  via `memory_summarizer=`. `route()` now records every exchange once to
  a shared debate history (a `Memory` in LazyBridge's "shared use" mode,
  attached to every participant's `sources=[...]`), so members can see
  what others said instead of having to recap it themselves — reducing
  duplicated content across private memories — and the final transcript
  reflects the debate's real chronological order instead of each agent's
  own turn order. Fixed a gap found via live-testing: closing the debate
  raises `ConcludeSignal` (a `BaseException`, by design, so any nested
  agent can end the whole discussion instantly), which was unwinding
  straight past the transcript-recording code at every nesting level
  between the close and the top, leaving the recorded transcript with
  only its first entry. `route()` now records the propagated closing
  message before re-raising the signal, instead of losing it.

## [0.5.0] — 2026-08-02

### Added
- `lazytools.registry`: core, always-installed module for the ecosystem's
  DB registry + artifact catalog. `KNOWN_DBS`/`resolve_db()`/`status()` map
  a logical DB name to the env var that names it, per repo, declared in
  code (PR-reviewable, no shared config file). `register_artifact()`/
  `search_artifacts()`/`get_artifact()` give every repo an optional,
  stdlib-sqlite3-only per-repo artifact catalog (`*_ARTIFACTS_DB`);
  `search_everywhere()`/`get_everywhere()` fan out across all of them.
  `RegistryTools` exposes it as a LazyBridge tool provider. See
  `docs/registry.md`.
- `KNOWN_DBS` entries: `lazystats_depot` (`LAZYSTATS_RESULT_DEPOT_DB`) and
  `lazyportfolio_artifacts` (`LAZYPORTFOLIO_ARTIFACTS_DB`).
- `KNOWN_DBS`'s `regime_tools_db` entry (`LAZYTOOLS_REGIME_DB`) — LazyStats'
  own `RegimeDB` depot (fitted HMM params/figures/state sequences) backing
  the `regime_*` MCP tools. A separate store from `lazystats_depot`, which
  holds market-data-hub's persisted regime *run results*.
- `mcp_server`: the `registry` provider, exposing `RegistryTools` over MCP
  — read-only by default (`registry_status`/`artifact_search`/
  `artifact_get`); `artifact_register` only under `allow_write=True`/
  `--allow-unsafe`. Already in the default provider set (core, no extra).
- `setup_first_run.ps1`: prompts for `MARKET_DATA_DB` and all four
  artifact-registry DBs (`MARKET_DATA_ARTIFACTS_DB`, `PULSE_ARTIFACTS_DB`,
  `CRAWLER_ARTIFACTS_DB`, `LAZYPORTFOLIO_ARTIFACTS_DB`), previously
  invisible to this installer.

### Fixed
- `KNOWN_DBS`'s `crawler_raw` entry pointed at `CRAWLER_DB`, which
  LazyCrawler itself never reads (a LazyPulse-local convention for a
  different file) — corrected to `LAZYCRAWLER_NEWS_DB`.
- `registry.artifacts`: `search_artifacts`/`get_artifact` shared a
  connection helper with `register_artifact` that ran `CREATE TABLE`/
  `CREATE INDEX` schema DDL on every call — a read against an
  unconfigured/empty catalog silently created the DB file, and could raise
  on a read-only-mounted filesystem. Reads now use a genuinely read-only
  connection that never touches disk when the file is absent, correctly
  treats an existing-but-uninitialized file as an empty catalog, and
  percent-encodes the path (`?`/`#` are valid Linux filename characters
  but structurally significant in a `file:` URI).
- `docs/registry.md`'s quickstart example still showed `RegistryTools()`
  promising `artifact_register`, despite the new `allow_write` gate.

## [0.4.0] — 2026-07-30

### Added — two specialist agents, exposed as single MCP tools
- `optimizer_agent` (`portfolio-optimizer-specialist`) and `report_agent`
  (`report-specialist`): LLM-driven experts wrapping the `fin`/`report` tool
  surfaces, each exposed over MCP as **one tool** taking a single `task:
  string` argument — `lazybridge.Agent`'s existing `_is_lazy_agent` → `Tool`
  mechanism (`mcp_server/server.py::expand_tools`) already did this
  automatically; no server changes needed to wire it up.
- `optimizer_specialist` (`connectors/fin/optimizer_agent.py`, new — no
  `lazyfin` dependency, unlike the LazyFin-domain `connectors/fin/agents.py`)
  drives `DataHubTools` + `portfolio_optimizer_*` + `portfolio_tree_*`: picks
  flat vs. tree, validates before persisting, never overrides the tree's own
  mode derivation, only states figures that came from a tool result.
- `report_specialist` (`report/agents.py`, new) drives `ReportTools`/
  `ReportFiles` only — deliberately **not** wired to `datahub_*`/
  `statistical_*`/`regime_*`, so it structures/renders what a caller supplies
  rather than gathering data itself.
- **Both are opt-in only**, unlike every other provider here: the factory
  raises unless `allow_write=True` *and* the configured model's API key is
  present (`LAZYTOOLS_OPTIMIZER_AGENT_MODEL`/`LAZYTOOLS_REPORT_AGENT_MODEL`,
  default `deepseek-v4-flash`, needs `DEEPSEEK_API_KEY`) — so the tool is
  entirely absent from the surface, not present-but-limited, matching the
  `telegram`/`gmail`/`outlook` precedent. A real LLM call is a different
  risk profile than this server's other deterministic tools (cost,
  non-determinism, its own multi-step tool sequencing a per-name guard can't
  inspect from outside), hence the stricter default. Added a `-specialist`
  `UNSAFE_TOOL_PATTERNS` entry as a second-layer guard regardless.

### Added — `portfolio_tree_*` MCP tools (hierarchical tree over MCP, interoperable with Tree Studio)
- `PortfolioOptimizationTools` (`portfolio_optimizer_*`) only ever wrapped a
  single flat node — its own docstring said the full node-tree (parent/child
  hierarchies, per-node proxies) was "only exposed through Tree Studio /
  `V2Model.from_config` directly, not through this LLM-facing surface." Added
  a sibling provider, `PortfolioTreeTools` (`lazytools/connectors/fin/tree_tools.py`),
  closing that gap: `portfolio_tree_validate`/`_list`/`_load` (always on) and,
  in write mode, `_save`/`_delete`/`_estimate`/`_backtest`.
- **Real interop with Tree Studio, not an export/import translation.** A tree
  saved via `portfolio_tree_save` is a LazyPortfolio V2 config JSON file
  written to the exact directory and through the exact validate-before-write
  logic Tree Studio's own save endpoint uses (`lazyportfolio.v2.store`, new
  this release, extracted out of `tree_studio.py` so both processes call
  identical code) — it appears in Tree Studio's saved-model list immediately,
  and a tree built/edited in the GUI loads via `portfolio_tree_load`/`_list`.
  Shared via the `LAZYPORTFOLIO_TREE_MODELS_DIR` env var (both sides must
  point at the same directory for interop; each `list`/`save` response
  reports the resolved directory so a mismatch is visible, not silent).
- `portfolio_tree_estimate`/`_backtest` derive `flat`/`forward`/
  `forward_backward` from the tree's own `backtest.forward_enabled`/
  `hierarchy_mode` via `lazyportfolio.v2.mode.mode_from_config` (also new,
  promoted out of Tree Studio's `_v2_mode` so the two processes can't
  silently disagree on a saved tree's mode) — never chosen ad hoc. Both
  accept either an inline `config` or a saved `name`; optional
  `estimation_frequency`/`train_size`/`rebalance_frequency`/
  `transaction_cost_bps` override the tree's own values for that call only,
  without touching the saved file. Neither tool's response ever includes
  `synthetic_returns` or backtest curves — only weights, aggregate metrics,
  and provenance, matching this connector's existing no-raw-observations rule.
- `PortfolioTreeTools` gates its own write tools at construction
  (`allow_write`), unlike its sibling `PortfolioOptimizationTools` (which
  relies solely on the server's read-only name guard) — a deliberate,
  acknowledged inconsistency within the `fin` provider, not an oversight.
- Fixed a read-only guard gap: `portfolio_tree_estimate`/`_backtest` matched
  none of the existing `UNSAFE_TOOL_PATTERNS` (`optimizer_run`/
  `optimizer_backtest` require that literal substring); added `tree_estimate`/
  `tree_backtest` patterns.
- Fixed a stale contract test: `test_fin_optimizer_contract` asserted a
  7-tool set and an `OptimizationStore`-based constructor from
  `lazyfin.optimization`, both removed by the earlier V1→V2 port — silently
  asserting nothing every run since `lazyfin.optimization` doesn't exist and
  `pytest.importorskip` always skipped it. Replaced with
  `test_fin_provider_contract`, built through `default_providers(["fin"], ...)`
  against the real, live tool set.

### Added — `report` MCP provider (mount LazyReport on the server)
- LazyReport (`lazytools.report`) existed as a fully-built, tested module
  (`Memo`/`Section`/`TableBlock`/`FigureBlock`, `render_markdown`/`render_html`,
  `ArtifactResolvers`/`ecosystem_resolvers`, `ReportTools`, `ReportFiles`) but
  was never registered in `PROVIDER_FACTORIES` — it was unreachable over MCP.
  Added the `report` provider: always emits `render_memo` / `render_memo_html`;
  in write mode (`--allow-unsafe`) also emits `save_memo_html` /
  `save_memo_markdown` / `save_report` against a sandboxed `reports/`
  directory under the data home. Figures resolve from the regime depot
  (`regimes:`, same path `RegimeTools` writes to), on-demand market-data-hub
  charts (`chart:`), or a local file (`file:`) — no extra credentials needed,
  so `report` is always constructed like `datahub`/`statistical`.
- `default_providers()` now flattens a factory that returns a `list`/`tuple`
  of providers, not just a single one — `report` needs two
  (`ReportTools` + `ReportFiles`, the same pairing `lazytools.skills` already
  wires for agents) so `save_report` is reachable without colliding with
  `ReportTools`' own `save_memo_*` tool names.
- Fixed a read-only guard gap: `UNSAFE_TOOL_PATTERNS` matched `_save` (a
  writer *ending* in `save`, e.g. `regime_params_save`) but not a tool
  *starting* with `save_` — the shape of the new `save_memo_*` / `save_report`
  tools. Added a `save_` pattern so these stay off the read-only surface.

### Added — MCP server (`lazytools.mcp_server`, `lazytools-mcp`)
- New `lazytools.mcp_server` package and `lazytools-mcp` console script that
  **expose** LazyTools' tool providers over the Model Context Protocol — the
  mirror of the `connectors/mcp` client. Any MCP host (Claude Desktop, Claude
  Code, Codex) can now call `datahub_*`, `statistical_*`, `regime_*` and web
  search/crawl as native tools. The bridge is thin: each `lazybridge.Tool`
  already carries the JSON Schema (`tool.definition()`) MCP wants for
  `inputSchema` and an async dispatch (`tool.run()`) for `call_tool`.
- `build_server(providers, *, read_only=True, ...)` wires `list_tools` /
  `call_tool` on a low-level MCP `Server`; `serve_stdio(server)` runs it over
  the stdio transport MCP hosts launch; `default_providers(ids=None)` is the
  read-only provider menu (`datahub`, `statistical`, `regimes`, `web`).
- **Read-only by default.** Providers are built in their read-only shape and a
  secondary name guard (`UNSAFE_TOOL_PATTERNS`) drops obvious writers; mutating
  tools require explicit `--allow-unsafe` / `read_only=False`. Providers whose
  optional extra is absent are skipped at expansion time, so a bare `[mcp]`
  install serves datahub + statistical and regimes/web light up with their
  extras. Reuses the existing `[mcp]` extra (`mcp>=1.0,<2.0`).

### Added — series transformation layer + OLS/Ridge/Lasso regression tools
- `statistical_analysis` gains a generic `load_series` data path: any
  instrument argument now accepts `'<id>[|level|log_return|pct_change|diff]'`
  specs across ticker/factor/macro domains (default transform per domain:
  ticker `log_return`, factor `level`, macro `diff`), so the existing
  volatility/correlation/outlier tools can analyse prices in level, Fama-
  French factors or FRED macro series, not just ticker returns. Mixed-domain
  panels are outer-joined on dates; `load_returns` keeps its original
  behaviour for backward compatibility.
- Three new tools — `statistical_regression_ols`, `statistical_regression_ridge`,
  `statistical_regression_lasso` — fit univariate/multivariate OLS
  (statsmodels, robust/HAC standard errors) and Ridge/Lasso (scikit-learn,
  cross-validated alpha by default) between any hub series read only through
  market-data-hub. Max 10 regressors; results are coefficients and
  diagnostics only, never the raw series. Requires `lazystats[regression]`.

### Added — one-step render-and-save report tools
- `ReportTools(files=ReportFiles(...))` now also exposes `save_memo_html` and
  `save_memo_markdown`: they render a memo AND write it to the sandboxed
  `base_dir` in a single tool call, returning just the path. This is required
  for an autonomous agent to produce a report **with figures** — a
  self-contained HTML embeds base64 images and is far too large to route back
  through the model from `render_memo_html` into `save_report(content=…)`
  (the model truncates it). The bytes now never enter the LLM's token stream.
- `ReportFiles.save(filename, content)` is the public write method (the
  `save_report` tool and the new render-and-save tools share it).

### Added — Black-Litterman views wired into the tree optimizer
- `portfolio_tree_estimate` accepts `constraints.views`/`view_tau`/
  `view_covariance_policy` per node — an LLM can now express macro views
  (e.g. "SPY: +8% expected return, 60% confidence") and have them blended
  into the tree's expected-return estimates via Idzorek confidence-scaled
  Black-Litterman, not just consume a fixed benchmark allocation.
- Fixed a LazyBridge MCP schema bug that rejected real tree configs: a
  `dict[K, Any]`-typed nested value (e.g. `constraints.views`) was forced
  to `{"type": "string"}` by the `Any` fallback instead of `{"type":
  "object"}`, silently corrupting any config containing one.
- Fixed the `web` (LazyCrawler) provider defaulting to an always-empty
  `:memory:` cache with no indication when no explicit `db=`/env var was
  set — now resolves through `LAZYCRAWLER_NEWS_DB` and warns instead of
  staying silent.

### Changed — centralized DB path resolution, `--config` for the MCP server
- The regime depot path (used by both the `regimes` provider and the
  `report` provider's `regimes:` figure resolver) and the news cache path
  now resolve through one canonical chain each (`lazystats.regimes.
  resolve_depot_path()`, `lazycrawler.config.resolve_news_db_path()`)
  instead of each caller computing its own default independently — the
  exact class of bug that let one caller's explicit path get silently
  overridden by another's default elsewhere in the same process.
- `lazytools-mcp --config <path.json>` (or `LAZYTOOLS_MCP_CONFIG`)
  populates every provider factory's `data_source` dict from one file,
  instead of setting each env var separately.
- **Fixed after external audit**: `stats_agents` constructed real
  `lazybridge.Agent` instances unconditionally, with no `allow_write`/
  credential gate — unlike `optimizer_agent`/`report_agent`, which already
  required both. `AnalystConfig.hub_db` was only threaded into the report
  specialist's resolver; every other tool builder (`DataHubTools`,
  `StatisticalAnalysisTools`, `RegimeTools.market_data_path`) silently fell
  back to market-data-hub's own default, risking a single run reading two
  different databases. `RegimeTools`' write/read tools only re-pointed the
  shared regime depot at construction time, not before each call — building
  a second `RegimeTools` instance for a different depot elsewhere in the
  same process could silently redirect an earlier instance's writes; every
  tool call now re-asserts its own depot immediately before delegating.

## [0.3.3] — 2026-07-12

### Added — report figures (charts and images in memos)
- `FigureBlock` on `Section`: a figure named by canonical `scheme:key`
  artifact ref (the `lazydatacore.ArtifactRef` string shape, parsed with
  stdlib only). `render_html` embeds each figure as a base64 data URI —
  one self-contained HTML file; `render_markdown` degrades to an italic
  `Figure: caption (ref)` line.
- `ArtifactResolvers` (`report/artifacts.py`): per-scheme registry →
  `(bytes, mime)`. Core schemes `file:` (optional `file_base_dir` sandbox)
  and `bytes:` (inline base64, MIME sniffed); unregistered schemes fail
  loudly at resolve time.
- `ecosystem_resolvers()` (`report/resolvers.py`): registers `regimes:`
  (LazyStats depot plots, needs `RegimeDB.get_plot` — LazyStats#7),
  `crawler:` (LazyCrawler artifact blobs by `content_hash` —
  LazyCrawler#36) and `chart:`; every producer imported lazily at resolve
  time, duck-typed stores injectable.
- `report/charts.py` + new `charts` extra (matplotlib): on-demand PNG
  charts from any market-data-hub series. `chart_series()` (fetch via
  `extract_series` + headless render), `render_series_png()` (pure
  DataFrame → PNG), `parse_chart_spec()` for `chart:` querystring refs.
- `ReportTools(artifacts=...)` threads a resolver registry into
  `render_memo_html`; memo shape in tool descriptions documents `figures`.

## [0.3.2] — 2026-07-12

First tagged public release. Version `0.3.1` was a source-only bump: it was
never published anywhere (no Git tag, no PyPI artifact) and is superseded by
this release without a changelog entry of its own.

### Distribution
- lazytoolkit is distributed **exclusively via GitHub**: install with
  `pip install "lazytoolkit @ git+https://github.com/selvaz/LazyTools.git@v0.3.2"`
  or from the wheel attached to the GitHub Release (SHA-256 checksums
  published alongside). Only LazyBridge lives on PyPI; `lazytoolkit` is not
  and will not be a PyPI package.
- The release workflow now builds wheel + sdist, verifies the built wheel's
  `Requires-Dist` metadata, smoke-installs the wheel in a clean venv, and
  attaches the artifacts with checksums to a GitHub Release (it no longer
  targets PyPI).

### Fixed — distribution metadata
- The `web` extra declared a bare `lazycrawler>=0.14` requirement: LazyCrawler
  is not on PyPI, so the name could never resolve and was a
  dependency-confusion exposure (the PyPI name is unregistered). It is now an
  immutable direct reference to the LazyCrawler repository.
- Dependencies confirmed on the stable core line: `lazybridge>=1.0.1,<2.0`.

### Fixed — raw series, file loading and unbounded output out of the default agent surface (audit CA-02/CA-11/CA-12)
Architectural invariant restated by the user and applied across the board:
an agent never carries a time series through its own context — it passes
symbols/ids in and gets bounded results out; tools run inside the process
and read from market-data-hub, never the other way around.

- **CA-02** — `datahub_get_series`/`datahub_get_returns` (raw matrices) are
  no longer in `DataHubTools`'s default profile. New `allow_raw_series=True`
  opt-in for explicit verification/spot-checking, still capped at 500 rows.
  Mirrored in market-data-hub itself: `agent_tools.TOOL_FUNCTIONS` no longer
  includes `tool_get_series`/`tool_get_returns`; they moved to
  `RAW_SERIES_TOOL_FUNCTIONS` (opt-in, same cap).
- **CA-11** — `RegimeTools` no longer exposes `lazystats.regimes.tools.
  load_time_series` (arbitrary `file_path` read from disk) at all, gated or
  not. Replaced with `regime_load_from_datahub` — symbols/dates/frequency/
  data_key in, a bounded summary out, market-data-hub as the sole source.
- **CA-12** — `regime_get_changes` and `regime_db_get_state_sequence` now
  hard-cap their output (200 changes / 500 timesteps) at the bridge even
  when the caller passes `last_n=0` ("return everything"); both report a
  `truncated` flag and the applied `hard_cap`.

### Fixed — `ResolveTools` deprecated: it bypassed market-data-hub (audit CA-03)
- `connectors.fin.ResolveTools.get_financial_facts` fetched RAW EDGAR company
  facts directly through its injected client — no DB, no coverage, no run
  ledger, no provenance, exactly the direct-fetch pattern `EdgarTools`/
  `MarketDataTools` were already deprecated for. Now warns at construction
  with the same one-release-compatibility discipline, pointing to
  `datahub_resolve_instrument` + `datahub_get_financial_facts` /
  `datahub_ensure_financials`.
- New cross-repo boundary test (`test_no_direct_finance_clients.py`):
  asserts `connectors/fin/agents.py` never imports `connectors.edgar` /
  `connectors.marketdata`, and that `pm_supervisor`'s default tool list never
  silently grows to include a direct-fetch provider.

### Added — `connectors/regimes`: closes the last LLM-callability gap (plan v3.1 Fase 6)
- New `RegimeTools` provider wraps `lazystats.regimes`'s ~27 HMM/MS
  regime-detection functions (`fit_regimes`, `get_current_regime`,
  `get_regime_changes`, `regime_store_*`, `regime_params_*`, `db_*` depot
  inspection/mutation, ...) as LazyBridge tools — before this connector,
  none of them were reachable by an agent through LazyTools. Uses
  `Tool.wrap`'s native `Annotated[type, "description"]` support directly on
  the migrated functions, no reimplementation.
- 18 read tools always exposed; 9 write tools (fit, persist, delete) gated
  by `RegimeTools(allow_write=True)`.

### Fixed — statistical_analysis no longer duplicates lazystats' math
- `StatisticalAnalysisTools` now delegates volatility/correlation/outlier
  computation to `lazystats.core.returns` instead of carrying a second,
  independent implementation of the same formulas (drift risk: a future fix
  in one repo would silently not propagate to the other). Tool signatures,
  output shape and golden numbers are unchanged.

### Added — `connectors/fin`: LazyFin's agentic surface moves here (plan v3.1 Fase 5)
- **`lazytools.connectors.fin`**: the five LazyFin tool providers
  (`PortfolioTools`, `RiskTools`, `OptimizerTools`, `ScoringTools`,
  `ResolveTools`) and the five agent factories (`pm_supervisor`,
  `filing_analyst`, `value_selection`, `macro_analyst`, `geo_risk_analyst`)
  now live in LazyTools — the single LLM bridge. LazyFin keeps the pure
  kernel; its own copies are one-release deprecation shims. Requires
  `lazyfin` (git-installed, no PyPI extra by design).

### Added — datahub connector: hub identity/financials/health tools
- New read tools mirroring market-data-hub's plan-v3.1 surface:
  `datahub_resolve_instrument`, `datahub_get_price_summary`,
  `datahub_get_financials_coverage`, `datahub_get_financial_facts`,
  `datahub_get_statement`, `datahub_get_job_status`,
  `datahub_get_ingestion_health`.
- New gated write tools (only with `allow_refresh=True`):
  `datahub_ensure_price_history`, `datahub_ensure_financials`. The backend
  passes the hub-side `allow_write=True` itself — gating stays in the
  provider construction.

### Deprecated — direct-fetch financial tools
- **`MarketDataTools`** and **`EdgarTools`** now emit a `DeprecationWarning`
  at construction: market-data-hub is the sole data owner; use the hub-backed
  `DataHubTools` instead. Kept for one compatibility release.

### Added — datahub connector: opt-in `datahub_refresh_prices` write tool
- **`DataHubTools(allow_refresh=True)`** now exposes market-data-hub's
  `tool_refresh_prices` as the write tool `datahub_refresh_prices` (download
  prices from Yahoo, persist into the hub DB, rebuild coverage). The surface
  stays read-only by default. This restores full parity with the (now removed)
  ToolProvider that market-data-hub used to ship — this connector is the one
  LazyBridge binding for the hub.
- **Contract tests against the real hub** (skip when it is not installed): a
  signature-parity guard between the `DataHubBackend` Protocol and
  `market_data_hub.agent_tools.tool_*` (the drift the hand-mirrored Protocol
  could not detect), plus an end-to-end call through `MarketDataHubBackend`.

### Removed — `datahub` PyPI extra (dependency-confusion hardening)
- Dropped `lazytoolkit[datahub]`: market-data-hub is a private, git-installed
  package, so the bare PyPI name could never resolve — and could be squatted.
  Install the hub directly:
  `pip install 'market-data-hub @ git+https://github.com/selvaz/market-data-hub.git'`.
  The connector still imports lazily and raises a clear `ImportError` hint.

### Added — Telegram 4096-char message chunking (0.3.1)
- **`split_message` / `MAX_MESSAGE_CHARS`** in
  `lazytools.connectors.telegram`: splits text into Bot-API-acceptable
  chunks (≤4096 chars), preferring paragraph → line → space breaks and
  hard-cutting only as a last resort.
- **`telegram_send_message` now chunks long text** instead of failing: the
  Bot API rejects `sendMessage` payloads over 4096 characters outright, so
  a long model answer previously errored the whole send. One confirmation
  grant still covers the one logical message (all its chunks). The tool's
  return value lists every sent `message_id`, comma-separated.

### Added — Telegram document attachments + report file output
- **`telegram_send_document`** — the Telegram connector can now send file
  attachments, not just text. `TelegramClient.send_document(chat_id, document,
  filename, caption)` uploads via the Bot API `sendDocument` (multipart, with
  the same bot-token redaction on error as the other calls), and `TelegramTools`
  exposes `telegram_send_document(chat_id, file_path, caption)` behind the
  **identical Allowlist + one-shot `ConfirmationGate`** as `telegram_send_message`.
  Enforces the 50 MB Bot API limit, truncates captions to 1024 chars, and reads
  the file + uploads off the event loop (`asyncio.to_thread`). Because
  `file_path` is typically model-controlled, `TelegramTools(attachments_dir=…)`
  confines uploads to a directory (symlinks resolved) — set it whenever the tool
  is exposed to an LLM so an agent can't attach arbitrary host files.
- **`lazytools.report.ReportFiles`** — a `ToolProvider` exposing `save_report`
  (filename, content) → writes the report to a file under a sandboxed `base_dir`
  and returns the absolute path. Filenames are reduced to their basename and
  hardened (no path traversal); the extension must be one of
  `md/markdown/html/htm/csv/txt/json` (else `.md` is appended). Refuses to write
  through a pre-existing symlink or any path that resolves outside `base_dir`.
  Pairs with `render_memo` and `telegram_send_document` to render → persist → attach.

### Added — local Outlook desktop connector
- **`lazytools.connectors.outlook`** — a `GmailClient`/`GmailTools` mirror
  pointed at the copy of Outlook **already running and signed in** on the
  local Windows machine, over COM (MAPI), instead of a cloud API. No OAuth,
  no API quota, no Pub/Sub — at the cost of running where Outlook desktop
  lives. New `outlook` extra pulls `pywin32` (Windows-only marker, so the
  install is a no-op elsewhere; the connector imports without it and only
  `OutlookClient.connect()` needs it).
  - `OutlookClient` / `OutlookService` — duck-typed `list_message_ids` /
    `get_message` / `create_draft` / `send_message`. `get_message` returns the
    **same Gmail-shaped resource** (`payload.headers` + `snippet`), lifting the
    genuine top-most `Authentication-Results` out of `PR_TRANSPORT_MESSAGE_HEADERS`
    (first-wins, so a body-forged copy is ignored) and resolving Exchange
    senders to their SMTP address. Header parsing reuses the existing
    provider-agnostic `parse_authentication_results`.
  - `OutlookTools` / `OutlookSendBlocked` — `outlook_list_emails` /
    `outlook_get_email` / `outlook_create_draft` / `outlook_send`, with the
    identical Allowlist + one-shot (task-scopable) `ConfirmationGate` guarding
    the send path as `GmailTools`. Structured filters compile to an Outlook
    Restrict (`@SQL=` DASL) expression.
  - `testing.FakeOutlookService` for tests that never touch COM.

## [0.3.0] — 2026-06-11

### Changed (breaking) — code_support write access is now a gated capability
- **`claude_code` / `codex` are read-only by construction.** `mode="write"`
  is no longer an argument (`claude_code` keeps `read`/`plan`; `codex` drops
  `mode` entirely): the LLM controls tool *arguments*, so write access must
  not be one. Writes live behind the new **`CodeWriteTools`** provider —
  mandatory existing `base_dir` sandbox (every call's `cwd` must resolve
  inside it; escapes raise `CodeWriteBlocked` without burning a grant),
  one-shot `confirm_write()` gate per write call by default (task-scopable,
  mirroring the Gmail send tools), Codex writes keep the git rail
  (`codex_skip_git_check=False`). Exposes `claude_code_write` (and
  `codex_write` with `codex=True`). The write tools are async so task-scoped
  grants bind correctly.
- **CLI results are labelled untrusted.** `claude_code` / `codex` /
  `CodeWriteTools` successes now return
  `{"result": ..., "content_is_untrusted": true}` (repo-derived text is a
  prompt-injection surface); connector-level failures stay plain
  `"[claude_code] ..."` / `"[codex] ..."` strings.
- **`build_cli_collaboration` defaults to the read-only three-session
  pipeline** (Claude Code analyst + Codex critic, both read-only, plus a
  synthesizer that writes the *plan*). `execute=True` now requires
  `base_dir=` (internal ungated writer, sandbox + git as rails) **or**
  `writer=` (bring your own `CodeWriteTools` — the only way to run a
  gate-enabled executor, since the caller must hold the instance to call
  `confirm_write()` while the pipeline runs; post-review fix from #32).

### Fixed
- **`build_cli_collaboration` crashed on released lazybridge builds.** It
  imported `lazybridge.dedup_guard`, which does not exist in lazybridge
  0.9.0 (PyPI) — the pipeline could not even be constructed there, and no
  test built it. The `DeduplicateGuard` import now degrades gracefully on
  older lazybridge, and the new tests construct the pipeline.

### Added
- **Gmail history & push surface** (`lazytools.connectors.gmail`) — the
  client plumbing for event-driven mail intake (consumed by LazyPulse's
  `GmailPushInbox`): `GmailClient.get_history_id()` (cursor anchor via
  `users.getProfile`), `GmailClient.list_history_message_ids()`
  (`users.history.list` with `historyTypes=messageAdded`, bounded
  pagination, de-duplication, and an HTTP 404 ->
  `GmailHistoryExpired` mapping so callers know to resync), and
  `GmailClient.watch()` / `stop_watch()` to arm/disarm Gmail push
  notifications onto a Cloud Pub/Sub topic. `GmailHistoryExpired` is
  exported from `lazytools.connectors.gmail`. `FakeGmailService` grows
  the same surface (`add_message()` advances a fake history cursor;
  `history_expired` simulates retention expiry) so downstream adapter
  tests stay network-free. See *Gmail -> History & push notifications*.
  Cursor safety (post-review hardening): the returned cursor never
  advances past a message that was not returned — a capped walk resumes
  from the last fully consumed history record, and a single oversized
  record is consumed whole so the caller always makes progress.

### Fixed
- **SSRF URL guard: legacy numeric IP literals.** `validate_public_url` now
  recognizes the legacy numeric host forms that resolvers normalize to an IP
  (decimal `2130706433`, hex `0x7f000001`, octal `0177.0.0.1`, short dotted
  `127.1`) as IP literals and applies the same non-global block, instead of
  treating them as DNS names. Previously these could bypass the loopback/
  private-IP refusal for callers not pinning `allowed_hosts`. The check stays
  purely syntactic (no DNS, no I/O). (#27)

## [0.2.0] — 2026-06-10

### Added
- **SEC EDGAR connector** (`lazytools.connectors.edgar`, extra `[edgar]`) —
  `EdgarClient` against the official, free SEC APIs (company_tickers,
  submissions, XBRL companyfacts, Archives documents) and an `EdgarTools`
  provider with `edgar_resolve_company`, `edgar_list_filings`,
  `edgar_get_filing`, `edgar_company_facts`. The client requires a declared
  `user_agent` (SEC fair-access policy), throttles requests (~10 req/s),
  hard-caps every response body, re-validates redirects against the pinned
  SEC hosts, and labels filing text `content_is_untrusted`.
- **Market-data connector** (`lazytools.connectors.marketdata`, extra
  `[marketdata]`) — `MarketDataClient` over a swappable `MarketDataAdapter`
  protocol, with the free, key-less `StooqAdapter` (stooq.com CSV) first;
  `MarketDataTools` exposes `prices_get` / `prices_history` (`1m`/`3m`/`6m`/
  `1y`/`5y`). All prices are strings, so downstream `Decimal` parsing never
  loses precision.
- **LazyReport** (`lazytools.report`, no extra) — deterministic, generic
  memo rendering: `Memo`/`Section`/`TableBlock` pydantic models plus
  `render_markdown` / `render_html` (pure functions, fully HTML-escaped) and
  a `ReportTools` provider (`render_memo`, `render_memo_html`). PDF rendering
  is deliberately deferred (heavy dependency).
- **SSRF URL guard** (`lazytools.safety.urls`) — `validate_public_url` /
  `UrlBlocked`: http(s)-only schemes, optional host pinning, non-global
  literal IPs refused; applied by the new connectors to every constructed URL
  and every redirect target.
- **Testing fakes** — `FakeEdgarClient` and `FakeMarketDataAdapter` in
  `lazytools.testing` with small Apple-ish canned data.

### Added
- **`TelegramClient.close()` + context-manager support.** The HTTP connection
  pool created by `from_token()` can now be released explicitly
  (`with TelegramClient.from_token(...) as client: ...`).
- **Real-SDK MCP integration tests.** A toy FastMCP stdio server now exercises
  the sync-discovery → cross-loop-call path and the async context-manager
  round-trip; the `mcp` extra is part of `[test]` so CI runs them instead of
  silently skipping.
- **Gmail read tools — `gmail_list_emails` and `gmail_get_email`.** `GmailTools`
  now exposes four tools instead of two: a structured inbox search
  (`gmail_list_emails`, filtering by `sender` / `subject` / `contains` /
  `unread` / raw `query`, AND-combined, with `max_results`) and a single-message
  reader (`gmail_get_email`, headers + snippet). Both are ungated and work on
  the narrow `gmail.metadata` scope (metadata-format reads). The `GmailService`
  protocol seam (`list_message_ids` / `get_message`) is unchanged, so existing
  fakes keep working. `as_tools()` returns the read tools ahead of the existing
  `gmail_create_draft` / `gmail_send`.
- **Thread-safe `GmailClient`.** The googleapiclient-backed client guards its
  service calls so it can be shared across an agent's concurrent tool calls.

### Security
- **`skill_builder_tools` is now sandboxed (breaking).** The builder tool used
  to expose `build_skill` to the LLM unsandboxed: LLM-chosen `source_dirs`
  (arbitrary file read via later queries), LLM-chosen `output_root`, and an
  `overwrite=True` default that `rmtree`-d whatever already existed at the
  target path. `skill_builder_tools(base_dir=...)` is now **required** — source
  dirs must resolve inside the sandbox and bundles are always written to
  `<base_dir>/generated_skills`. Additionally `build_skill(overwrite=True)`
  refuses to delete a directory that does not look like a skill bundle (no
  `manifest.json`), for direct callers too.
- **`claude_code(mode="read")` no longer allows Bash.** `--allowedTools`
  pre-approves tools rather than sandboxing them, so the previous
  `Read,Bash,Grep,Glob` set gave "read" mode arbitrary command execution. Read
  mode is now `Read,Grep,Glob`; use `mode="write"` when commands are needed.
- **Telegram bot token no longer leaks into error messages.** The Bot API
  embeds the token in the request URL and `httpx` error text includes the URL;
  `TelegramClient` now redacts the token from all re-raised errors (and
  suppresses exception chaining, which would have carried the original
  message into logged tracebacks).
- **Gateway refuses to send `api_key` over plain HTTP.**
  `JsonHttpExternalToolClient` now raises at construction when a bearer key is
  combined with a non-HTTPS `base_url` (loopback addresses excepted, for local
  development gateways).
- **Gmail header-injection guard.** `_encode` rejects CR/LF in `to` / `subject`
  explicitly instead of relying on the Python version's stdlib behaviour.
- **`ConfirmationGate` is now thread-safe.** `grant`/`consume` are guarded by a
  lock so a grant issued from a review-queue/UI thread can never be double-spent
  by concurrently consuming workers.
- **Skill indexing skips hidden directories.** `build_skill` no longer descends
  into `.git` / `.venv` / other dot-directories (previously only dot-*files*
  were skipped), keeping vendored and internal files out of bundles.
- **Gmail OAuth token written world-readable.** `GmailClient.from_credentials`
  persisted the cached token with the process umask, so the long-lived OAuth
  refresh token could land at mode `0644` and be read by any local user. The
  token file is now `chmod`-ed to `0600` after every write (which also tightens
  a pre-existing token file).

### Fixed
- **MCP connector now works with the real SDK in every usage pattern.** The
  official SDK's sessions are loop- and task-affine. Previously the sync
  `as_tools()` facade (what `Agent(tools=[MCP.stdio(...)])` triggers) connected
  on a throwaway `asyncio.run` loop, so discovery succeeded but **every
  subsequent tool call failed** with `ClosedResourceError`; closing from a
  different task also tripped anyio's "exit cancel scope in a different task"
  error. Each `MCPServer` now owns a dedicated background event loop that all
  transport operations are dispatched to, and each SDK transport runs its
  session inside a single long-lived lifecycle task that both enters and exits
  the SDK context. Sync discovery, cross-loop tool calls, and the async
  context-manager pattern all work; covered by real-SDK integration tests.
- **MCP `deny=` can now skip a malformed tool.** Allow/deny filtering is
  applied to (namespaced) tool names *before* schema validation, so a denied
  tool with a non-`object` `inputSchema` no longer raises — which is exactly
  the escape hatch the error message recommends.
- **`MCPServer.aclose()` is terminal even when never connected**, matching the
  documented "closure is terminal" contract.
- **`alist_tools()` / `as_tools()` return a defensive copy** of the cached tool
  list; callers mutating the returned list can no longer corrupt the cache.
- **`read_folder_docs` docstring drift.** The docstring claimed a nonexistent
  path is reported as a plain string; it raises `FileNotFoundError` and is now
  documented as such (docs site updated to match).
- **DOCX table reader dropped its row filter.** `documents.read_docs` had a
  dead `or True` guard that made non-row table children (`<w:tblPr>`,
  `<w:tblGrid>`) be treated as rows; the reader now iterates only genuine
  `<w:tr>` rows.
- **MCP tool-cache race.** `MCPServer.alist_tools` read and refilled the
  discovered-tools cache outside any lock, so concurrent callers could issue
  duplicate `list_tools()` round-trips and clobber each other's cache. The
  check + refill is now guarded by the server's lock.

### Changed
- **Custom transports (`MCP.from_transport`) now run on the server's dedicated
  loop.** As part of the loop-affinity fix, *all* transport methods —
  including those of caller-supplied transports — execute on the
  `MCPServer`'s background loop, never the caller's loop. Transports must
  create loop-affine resources inside `connect()` rather than pre-binding
  them to the caller's loop (a pattern that already failed under the old
  sync `as_tools()` facade, which ran on a throwaway loop). In exchange,
  custom transports get the same guarantee as the SDK transports: one
  consistent loop for the whole connect → call → close lifecycle.
- The `[test]` extra now includes the `mcp` SDK so the real-server integration
  tests run in CI; `test.yml` / `release.yml` action versions aligned with
  `docs.yml` (`checkout@v6`, `setup-python@v6`).
- Corrected the external-gateway documentation: `lazytools.connectors.gateway`
  passes each tool's JSON response through to the agent **unmodified** and does
  not sanitise results. Sanitisation is the remote gateway's responsibility
  (previously the docstring overstated this as "sanitized tool results").
- Rebased ported-from-LazyBridge version narrative in the MCP connector and
  docs onto lazytoolkit's own `0.1.x` line (removed "since 0.7.9",
  "pre-1.0.x", "audit H-E", "0.7-era" references); behaviour is unchanged.
- Freshened model identifiers in docs/code examples to `claude-opus-4-8`.
- CI now enforces a coverage floor (`--cov-fail-under=70`).

### Added
- **Code Support Agent connector** (`lazytools.connectors.code_support`) —
  delegate coding work to the Claude Code and Codex CLIs, each in **CLI mode**
  (the CLI is the agent) or **MCP mode** (the CLI exposes its tools and your
  agent orchestrates them), and let them collaborate. Stdlib only
  (`subprocess`, `json`, `shutil`) for the CLI-mode tools; MCP mode needs the
  `mcp` extra. See the
  [Code Support Agent guide](https://tools.lazybridge.com/code-support/).
  - **Claude Code** — `claude_code(task, *, mode, cwd, session_id, timeout)`
    (CLI mode) wraps `claude -p ... --output-format json` (`read` / `write` /
    `plan` modes, `--resume`); `claude_code_mcp(...)` (MCP mode) runs
    `claude mcp serve` and exposes Claude Code's own tools (View/Edit/LS/Bash/…).
  - **Codex** — `codex(task, *, mode, cwd, resume_last, timeout, skip_git_check)`
    (CLI mode) wraps `codex exec ...` (`read` = `-s read-only`, `write` =
    `-s workspace-write --full-auto`); `codex_mcp(...)` (MCP mode) runs
    `codex mcp-server` and exposes its `codex` / `codex-reply` tools
    (experimental, per OpenAI).
  - `build_cli_collaboration(*, name, description, claude_model, codex_model,
    synthesizer_model, executor_model, execute)` — the multi-agent pipeline
    (Claude Code analyses → Codex critiques → synthesizer plans → executor
    implements) packaged as a **single named `Agent`** that drops into
    `Agent(tools=[...])` like the function tools. `execute=False` yields a
    read-only analyse-and-plan pipeline.
  - `check_clis_available()` — `shutil.which` check for both CLIs at startup.
  - The CLI-mode tools use `subprocess.run` (sync) and are dispatched to a
    thread pool by `Tool.run`, so the event loop stays free. Set
    `tool_timeout=None` on `LLMEngine` so the engine never cancels a running
    subprocess (which would orphan it). The MCP-mode factories are deny-by-
    default (`allow=`/`deny=` required), built on `MCP.stdio`.
- `CHANGELOG.md` and `SECURITY.md`.
- Expanded test coverage for `skills.doc_skills` (BM25 scoring, heading-aware
  chunking, `query_skill` modes, `build_skill` options) and a DOCX
  paragraph+table reader test.

---

## [0.1.0] — 2026-05-28 — initial extraction

First standalone release of **`lazytoolkit`** (import name `lazytools`), the
reusable tool-providers / connector-clients / safety-wrappers package extracted
from LazyBridge. `lazytools` depends only on `lazybridge`; it never imports
`lazypulse`, and `lazybridge` never imports `lazytools`.

> **Publishing note.** The first `0.1.0` upload to PyPI is performed **manually**
> with `twine` (the project must exist before OIDC trusted publishing can run);
> every subsequent tagged release is published by the `release.yml` workflow via
> PyPI Trusted Publishing.

### Added
- **Gmail connector** (`lazytools.connectors.gmail`, extra `[gmail]`) —
  `GmailClient` (thin Gmail REST wrapper, lazy Google imports) and `GmailTools`
  tool provider. `gmail_create_draft` is always available; `gmail_send` is
  gated by the safety layer. Includes DKIM/SPF/DMARC `Authentication-Results`
  parsing with authserv-id pinning.
- **Telegram connector** (`lazytools.connectors.telegram`, extra `[telegram]`) —
  `TelegramClient` (minimal Bot API wrapper over `httpx`) and `TelegramTools`
  tool provider with a gated `telegram_send_message`.
- **MCP connector** (`lazytools.connectors.mcp`, extra `[mcp]`) — `MCP` /
  `MCPServer` tool providers over stdio and Streamable HTTP transports,
  deny-by-default tool filtering (`allow=` / `deny=` required), namespacing,
  and a TTL'd tool-discovery cache.
- **External tool gateway** (`lazytools.connectors.gateway`) — adapt remote
  JSON-HTTP tool catalogues (Pipedream/Composio/Arcade/internal) into
  LazyBridge tools, with a same-origin redirect handler that refuses
  host/scheme changes so the gateway `Authorization` header can't leak.
- **Document reader** (`lazytools.documents`, extra `[docs]`) — read
  txt/md/pdf/docx/html from a folder or file for LLM consumption, sandboxed to
  a `base_dir` with file-count and per-file size caps when exposed as a tool.
- **Doc skills** (`lazytools.skills`) — index documentation folders into a
  portable BM25 (Robertson IDF) skill bundle and query it
  (locate/extract/summarize/answer modes); symlinks are skipped at index time.
- **Safety layer** (`lazytools.safety`) — `Allowlist` (case-insensitive target
  allow-list) and `ConfirmationGate` (one-shot, scope-bound grants) for gating
  dangerous tools.
- **Testing helpers** (`lazytools.testing`) — in-memory fakes for the connector
  Protocols.

### Security
- `read_docs` exposes a sandboxed tool surface: `base_dir` is mandatory when
  building a tool, paths that escape it are refused, and oversized files are
  skipped rather than read.
- `ConfirmationGate` issues one-shot, target- and scope-bound grants so a
  concurrent task can never spend another task's approval (no sticky global
  approval).
- Gmail OAuth token files are persisted with owner-only (`0600`) permissions.
