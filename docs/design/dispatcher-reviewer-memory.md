# Dispatcher reviewer memory

## Problem

The branch treats a session alias as evidence of ownership. Aliases are mutable lookup keys. An unrelated session can have the same alias and launch policy, an external reviewer can echo a requested alias without resuming, and copying an alias to another checkout leaves the native launch bound to the original checkout. PR comments also lack the provenance needed to stand in for native history.

## Invariants

- Dispatcher auto-review has at most one current native conversation per GitHub repository and PR in the bridge job store. The worker accepts history only with an exact native binding for that PR, the independent reviewer role, the engine, the checkout, and the effective launch policy. Changing the head or writer job ID does not change the PR identity.
- The worker checks reviewer independence against the current writer's engine and native ID. Only a completed review with a valid verdict can seed a later round.
- Fresh review is always available when there is no compatible history, the current runtime cannot resume safely, or the prior rollout cannot be loaded. A fresh review uses the same read-only policy and reviews the full current diff.

## Design

The dispatcher passes the PR URL to the local foreground review worker. The worker checks it against the checkout's repository and builds a case-insensitive repository and PR key. A per-PR lock serializes changes to that key. The worker reads the current native ID from the bridge job store and consumes the record before starting a turn. A crash or failed review thus leaves no reusable record. A successful review records the native ID again, so healthy Codex rounds keep the same native conversation. If the attempt using the previous conversation fails and time remains, the worker tries once more with a fresh conversation. Changed engines, checkouts, or policy bindings start fresh. Claude uses fresh reviews. Governed Claude cannot safely reattach across worker processes, and legacy Claude can return a different session ID on resume. This change only manages native identities that the worker can verify across rounds.

Dispatcher memory defaults to enabled. `dispatch --no-reviewer-memory`, `dispatch_start(reviewer_memory=False)`, and `[review] memory = false` bypass the memory path. An opted-out review leaves existing memory untouched.

## Removed or deferred

Remove automatic aliases, PR-comment replay, Quick session promotion, and the Navigator wrapper's alias-echo contract. Quick reviews before a PR exists and uses a temporary checkout. Navigator delegates native execution to an external command without trustworthy session evidence. Quick runs a fresh pre-PR review. Navigator wrappers own their conversation lifecycle. Existing task-claimed reviews keep their original task and executor bindings. Native history is local to the job store and compatible checkout. Cross-machine and cross-checkout migration are outside this design.
