---
name: lazytools
description: Use LazyTools to configure its MCP server, run asynchronous coding jobs, and manage projects, plans, tasks, and schedules.
---

# LazyTools

Choose the relevant guide:

- [MCP server](references/mcp-server.md)
- [Async code bridge](references/code-bridge.md)
- [Projects and schedules](references/projects.md)

Defaults that apply to every writer job (LazyTools 0.18+; details in the code bridge guide):

- **Auto mode + cards** is the default local writer mode; `--strict` gives the old profile and has no effect on cloud jobs.
- **Explicit model choice:** `--engine` + `--model` + `--effort` bypass the quota router; with `--tier`, explicit values override the pick and the override is recorded.
- **Writer work only through the bridge** (or the dispatcher); read-only reviews are exempt.
- **Ask the minimum:** writer jobs get the shared preamble automatically. A lead or CEO decides delegated ticket classes itself and escalates only owner-only classes, in one batched message with proposed defaults.
- **Long waits always have a deadline or a monitor** (`wait --timeout`); never wait unbounded.
