# Async code bridge

Install the `engines` extra for Claude jobs and quota-aware tiers. Set the top-level `root` workspace path in `~/.lazytools/code-bridge.toml`; `--root` overrides it, and the launch directory is used only when neither is set. Authenticate the local coding runtimes first.

```sh
lazytools-code-bridge route --tier writing --cwd <repo>
lazytools-code-bridge run --detach --tier writing --cwd <repo> --task @brief.md --session writer --json
lazytools-code-bridge pending --json
lazytools-code-bridge wait <job-id>
lazytools-code-bridge result <job-id> --json
```

Retain the detached launch's job ID; launch a background waiter if the host supports it. A waiter timeout does not cancel the job. Poll pending tickets while waiting; inspect the command and reason and obtain any needed authorization. Then use `lazytools-code-bridge approve <approval-id>` or `lazytools-code-bridge reject <approval-id> --reason "reason"`. Tickets expire as rejections. Recover IDs with `lazytools-code-bridge jobs --all`; inspect with `lazytools-code-bridge status <job-id>`. Use the same `--db` on lifecycle commands if selecting a non-default store. Verify the resulting diff and tests yourself.

Rejection reasons reach Claude and gated application-tool calls. Codex's app-server protocol accepts only `decline` for a native command or file-change approval response, with no message field, so a reason cannot be returned to Codex for those native approvals.

Tiers are `basic`, `writing`, `thinking`, and `critical`; `route` previews quota-based selection without launching. `--engine codex` or `--engine claude` selects an engine directly, or restricts a tier. A session alias stays tied to its engine and repository. Run the reviewer after the writer finishes, because jobs share a repository lock:

```sh
lazytools-code-bridge run --detach --tier writing --review-of <job-id> --cwd <repo> --task "Review the changes; report defects and do not edit." --session reviewer --json
```

`--review-of` requires a tier and selects the opposite engine when installed. If only the writer engine is installed, it uses a new conversation, records `same-provider-fresh`, and refuses `--session`. An installed but ineligible opposite engine still requests human review. A bridge review is still write-capable; use the read-only MCP review tools `codex_code_review` or `claude_code_review` when permissions must prohibit edits.

Give each job one deliverable. A durable brief should have headings Goal, Context, Constraints, Done when, and Report, with measurable checks. Ask for an early useful commit and incremental commits when appropriate: automatic continuation after a turn timeout requires observed committed progress. `run --timeout` limits a turn; `wait --timeout` only limits waiting. Inspect failure and workspace evidence before restarting work.
