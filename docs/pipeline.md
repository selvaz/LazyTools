# Pipeline v1 runbook

`lazytools-pipeline` wakes a checkpointed workflow for `selvaz/LazyTools`.
`produce RUN BRIEF --title TITLE` submits a Codex Cloud task and opens a
draft PR. `land PR [--reviewer claude|codex]` checks the pinned head, reviews
it, asks the writer for up to two corrections, and hands the ready SHA to
the lead. `decide RUN --sent RECEIPT` and `decide RUN --not-sent` record a
lead decision for an uncertain submission.

Use Python 3.11 or later with LazyTools installed. Install the `engines`
extra for Claude review and the `test` extra for offline tests. Git, GitHub
CLI, Bash, and the relevant native Codex and Claude logins must be
available for live runs. The reviewing account must be allowed to post
independent-review receipts by the merge gate. By default the gate
allows the repository owner.

Each `produce` or `land` wake checks for `git` and `gh`, then runs
`gh auth token --hostname github.com` before opening the run ledger. This
checks for a stored credential locally and discards the command's output.
The pipeline clears token environment variables before this check and
handles network failures when the GitHub API is called. If a login expires,
renew it as the account that runs the waker. Use `gh auth login --hostname github.com` for
GitHub, `codex login` for Codex Cloud, or `/login` in Claude Code for the
Claude reviewer.

| Setting | CLI option | Environment variable | Default |
| --- | --- | --- | --- |
| Directory holding `.runs` | `--workspace PATH` on all commands | `LAZYTOOLS_PIPELINE_WORKSPACE` | `~/.lazytools/pipeline` |
| Codex Cloud environment for the LazyTools repository | `--cloud-environment ID` on `produce` and `land` | `LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT` | Repository entry in `[cloud.codex.envs]` |
| Pending writer deadline in seconds (cloud and local) | `--writer-deadline SECONDS` on `produce` and `land` | `LAZYTOOLS_PIPELINE_WRITER_DEADLINE` | 10,800 (3 hours) |
| Versioned merge gate script | `--gate PATH` on `land` | `LAZYTOOLS_PIPELINE_GATE` | Supply the path to `safe_merge.sh` |
| Bash executable | `--bash COMMAND` on `land` | `LAZYTOOLS_PIPELINE_BASH` | `bash` on `PATH` |
| Qualified Codex reviewer SHA-256 | | `LAZYTOOLS_PIPELINE_CODEX_SHA256` | Built-in qualification below |

CLI options override the environment. The Codex Cloud environment variable overrides
the code bridge mapping for the checkout's origin `owner/name`; configure that fallback
under `[cloud.codex.envs]` as described in [Code bridge cloud setup](code-bridge-cloud-setup.md).
For a Bash executable outside
`PATH`, pass its absolute path. On Windows, if `bash` on `PATH` is the
System32 WSL launcher, select Git Bash explicitly with `--bash` or
`LAZYTOOLS_PIPELINE_BASH`. LazyBridge discovers Codex and accepts
`CODEX_BIN` as an explicit executable path. The Python interpreter that
launches the waker also runs its child processes.

The built-in Codex reviewer qualification is for the Windows executable
reporting `codex-cli 0.167.0-alpha.4.1` with SHA-256
`83f5c2dd2ac2902e0d96ba5d8ccdd27d513f57df4a9ab73e06a5a518028e9a2f`.
To requalify a replacement, set `CODEX_BIN` to the candidate executable and
`LAZYTOOLS_PIPELINE_CODEX_SHA256` to its full SHA-256 digest in a test shell.
Run the Codex Live T6 confinement test below with that configuration. Only
set the digest in the live runner after T6 passes for that exact executable.
The runner checks the digest and the effective permissions on reviewer startup.
Correct local setup errors and rerun the same command to resume the checkpoint.

Run the PowerShell examples from the LazyTools checkout. Set the workspace
to a writable location for the ledgers and reviewer evidence.

~~~powershell
$pipelinePy = (Get-Command python).Source
$env:LAZYTOOLS_PIPELINE_WORKSPACE = Read-Host 'Enter the pipeline workspace path'
$env:LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT = Read-Host 'Enter the LazyTools Codex Cloud environment ID'
$pipelineGate = (Resolve-Path (Read-Host 'Enter the versioned safe_merge.sh path')).Path
$env:LAZYTOOLS_PIPELINE_GATE = $pipelineGate
$pipelineBash = if ($env:LAZYTOOLS_PIPELINE_BASH) { $env:LAZYTOOLS_PIPELINE_BASH } else { 'bash' }
$pipelineRuns = Join-Path $env:LAZYTOOLS_PIPELINE_WORKSPACE '.runs'
~~~

The pipeline calls the versioned gate in preview mode. Use a gate with
the independent-review check. Keep the workspace, gate path, reviewer
and Cloud environment consistent across wakes. To resume an existing
pipeline-v1 run, set the workspace to the directory holding its `.runs`
and use the original arguments. Checkpoints before revision 1 use a
different send key. Keep their ledgers available for investigation.

## Local writer

Pass `--writer local --repo-root PATH` to `produce` and `land` to use a local
LazyTools checkout. Set `LAZYTOOLS_PIPELINE_REPO_ROOT` to reuse the same path
across invocations. The local writer defaults to Codex and accepts
`--engine claude` with the `engines` extra installed. By default, `land`
uses the other engine for review.

Each job starts on a fresh branch at the pinned commit in a separate
checkout under the run directory. The detached [code bridge](code-bridge.md#auto-mode)
handles auto approvals and cards, including Codex's push block. The pipeline
uses the bridge job ID as its receipt and publishes the committed branch
with a regular fast-forward push. It refuses to publish to the repository's
default branch and leaves the merge to the lead.

Keep the run directory, writer flags, and bridge job store available across
wakes. If the submission outcome is uncertain, use
`lazytools-code-bridge jobs --all --json` with the same store to investigate.
`decide RUN --sent RECEIPT` accepts a verified full bridge job ID.

## Offline tests

~~~powershell
& $pipelinePy -B -m pytest tests/pipeline -q
~~~

Set `LAZYTOOLS_PIPELINE_TEST_CODEX_BIN` to the qualified Codex executable
to include the native startup test. That test uses a disposable
configuration and stops before submitting a turn.

The mutation switches below apply only to the test harness. These
commands intentionally fail. Confirm each failure is an assertion
about the injected defect, then clear the mutation environment variable.

~~~powershell
$env:PIPELINE_MUTATION = 'resubmit'
& $pipelinePy -B -m pytest tests/pipeline/test_pipeline.py -q -k t3_accepted_send
$env:PIPELINE_MUTATION = 'ignore-429'
& $pipelinePy -B -m pytest tests/pipeline/test_pipeline.py -q -k t4_retry_after
$env:PIPELINE_MUTATION = 'skip-gate'
& $pipelinePy -B -m pytest tests/pipeline/test_pipeline.py -q -k t5_gate_rejection
$env:PIPELINE_MUTATION = 'allow-review-tools'
& $pipelinePy -B -m pytest tests/pipeline/test_reviewers.py -q -k t6
$env:PIPELINE_MUTATION = 'skip-mcp-disable'
& $pipelinePy -B -m pytest tests/pipeline/test_reviewers.py -q -k codex_mcp_overrides_include_complete_disabled_transports
$env:PIPELINE_MUTATION = 'disable-all-mcp'
& $pipelinePy -B -m pytest tests/pipeline/test_reviewers.py -q -k codex_mcp_overrides_include_complete_disabled_transports
$env:PIPELINE_MUTATION = 'omit-verdict-schema'
& $pipelinePy -B -m pytest tests/pipeline/test_reviewers.py -q -k native_review_schema
$env:PIPELINE_MUTATION = 'early-green'
& $pipelinePy -B -m pytest tests/pipeline/test_pipeline.py -q -k ci_lone_success
Remove-Item Env:PIPELINE_MUTATION
~~~

## T1 and T2 on LazyTools

These seven small tasks create distinct, docs-only changes under
examples/pipeline-v1-smoke/ in the remote repo. Each runs both Plans to the
lead handoff. Their PRs remain drafts for lead verification.

Run the batches while the Cloud environment is otherwise quiet. Each batch
captures a bounded task-title window and compares it with the exact receipt
set in the local send ledgers. Every provider task row counts, including two
different IDs with the same rewritten title. An extra task fails the test
even when the total falls within the correction budget.

~~~powershell
$pipelineBatch = Get-Date -Format 'yyyyMMddHHmmss'
$pipelineBriefDir = Join-Path $pipelineRuns 'live-briefs'
New-Item -ItemType Directory -Force -Path $pipelineBriefDir | Out-Null
$pipelineCodex = & $pipelinePy -B -c "from lazybridge.engines.codex.app_server import codex_executable; print(codex_executable())"

function Get-PipelineCloudTasks {
    $snapshot = & $pipelineCodex cloud list --env $env:LAZYTOOLS_PIPELINE_CLOUD_ENVIRONMENT --limit 20 --json
    if ($LASTEXITCODE -ne 0) { throw 'Could not list recent Cloud task IDs' }
    ($snapshot | ConvertFrom-Json).tasks | Select-Object id, title
}

$receiptReader = @'
from pathlib import Path
from sys import argv
from lazybridge import Store

for index in range(1, len(argv), 3):
    run, produce, land = argv[index:index+3]
    for path in (produce, land):
        if not Path(path).is_file():
            raise SystemExit("Missing send ledger")
        with Store(db=path) as ledger:
            for key in ledger.keys():
                if key.startswith(f"send:{run}:"):
                    record = ledger.read(key)
                    if record["state"] not in {"sent", "result"}:
                        raise SystemExit(f"Unresolved send {key}")
                    print(record["receipt"])
'@

function Get-PipelineReceipts {
    param([array]$Rows)
    $ledgerArgs = @(foreach ($row in $Rows) {
        $row.Run
        (Join-Path $pipelineRuns "produce/$($row.Run)/state.sqlite")
        (Join-Path $pipelineRuns "land/$($row.PR)/state.sqlite")
    })
    $receipts = $receiptReader | & $pipelinePy -B - @ledgerArgs
    if ($LASTEXITCODE -ne 0) { throw 'Could not reconcile the send ledgers' }
    $receipts
}

function Assert-PipelineCloudWindow {
    param([array]$Before, [array]$After, [string[]]$Expected)
    $oldIds = @($Before | ForEach-Object { $_.id })
    $new = @($After | Where-Object { $_.id -cnotin $oldIds })
    $titles = @($new | Group-Object title -CaseSensitive)
    $counted = ($titles | Measure-Object Count -Sum).Sum
    if ($counted -ne $Expected.Count -or
        @($Expected | Sort-Object -Unique).Count -ne $Expected.Count -or
        @($new | ForEach-Object { $_.id } | Sort-Object -Unique).Count -ne $Expected.Count -or
        @($new | Where-Object { $_.id -cnotin $Expected }).Count) {
        throw "Cloud task-title window has $counted tasks and the ledgers expect $($Expected.Count) exact receipts"
    }
    $titles | Select-Object Name, Count
}

function Invoke-PipelineExample {
    param([string]$Case, [string]$Heading, [string]$Fact, [string]$Reviewer)
    $runId = "$pipelineBatch-$Case"
    $brief = Join-Path $pipelineBriefDir "$runId.txt"
    @"
Add examples/pipeline-v1-smoke/$runId.md to LazyTools.
Use the Markdown heading "$Heading" and one short paragraph stating this fact:
$Fact

Create only that Markdown file. Keep the wording concise and accurate.
Leave the change for the pipeline to publish and for GitHub CI to verify.
"@ | Set-Content -Encoding utf8 -LiteralPath $brief
    $produceOutput = & $pipelinePy -B -m lazytools.pipeline.waker produce $runId $brief --title "Document $Heading ($runId)"
    if ($LASTEXITCODE -ne 0) { throw "$runId produce stopped: $($produceOutput -join ' ')" }
    $produced = $produceOutput | ForEach-Object { $_ | ConvertFrom-Json } |
        Where-Object { $_.status -eq 'produced' } | Select-Object -Last 1
    if (-not $produced.pr) { throw "$runId did not produce a draft PR" }

    $landArgs = @('land', "$($produced.pr)", '--gate', $pipelineGate)
    if ($Reviewer) { $landArgs += @('--reviewer', $Reviewer) }
    $landOutput = & $pipelinePy -B -m lazytools.pipeline.waker @landArgs
    if ($LASTEXITCODE -ne 6) { throw "$runId land stopped: $($landOutput -join ' ')" }
    $ready = $landOutput | ForEach-Object { $_ | ConvertFrom-Json } |
        Where-Object { $_.status -eq 'ready' } | Select-Object -Last 1
    if ($ready.pr -ne $produced.pr -or $ready.head -notmatch '^[a-f0-9]{40}$') {
        throw "$runId did not reach a head-bound handoff"
    }
    [pscustomobject]@{ Run = $runId; PR = $ready.pr; Head = $ready.head; URL = $produced.url }
}
~~~

T1 passes when both rows reach the handoff with the current PR head.

~~~powershell
$beforeT1 = @(Get-PipelineCloudTasks)
$t1Pipeline = @(
    Invoke-PipelineExample -Case 't1-codex' -Reviewer 'codex' -Heading 'Pinned checks' -Fact 'CI results are checked against the exact PR head commit.'
    Invoke-PipelineExample -Case 't1-claude' -Reviewer 'claude' -Heading 'Draft delivery' -Fact 'The pipeline first opens a draft pull request for the generated branch.'
)
Assert-PipelineCloudWindow -Before $beforeT1 -After @(Get-PipelineCloudTasks) -Expected @(Get-PipelineReceipts $t1Pipeline)
$t1Pipeline | Format-Table -AutoSize
~~~

T2 passes when all five rows reach the handoff in sequence using the default
Claude reviewer without intervening operator actions.

~~~powershell
$beforeT2 = @(Get-PipelineCloudTasks)
$t2Pipeline = @(
    Invoke-PipelineExample -Case 't2-1' -Heading 'Writer receipt' -Fact 'A saved Cloud task ID is used to continue polling after a restart.'
    Invoke-PipelineExample -Case 't2-2' -Heading 'Independent session' -Fact 'The local reviewer has a separate provider session for each pull request.'
    Invoke-PipelineExample -Case 't2-3' -Heading 'Correction budget' -Fact 'A failing CI result can consume one of the two allowed corrections.'
    Invoke-PipelineExample -Case 't2-4' -Heading 'Unknown submission' -Fact 'An uncertain Cloud submission requires lead investigation.'
    Invoke-PipelineExample -Case 't2-5' -Heading 'Current-head review' -Fact 'A review receipt declares the SHA of the commit that was reviewed.'
)
Assert-PipelineCloudWindow -Before $beforeT2 -After @(Get-PipelineCloudTasks) -Expected @(Get-PipelineReceipts $t2Pipeline)
$t2Pipeline | Format-Table -AutoSize
~~~

The lead can sample the real gate on any ready PR with the command below.
Expected exit is 2 with a PASS summary that identifies its conversation comment
and head. The lead can also verify the CI rollup from the same head.

~~~powershell
$pipelinePr = $t1Pipeline[0].PR
& $pipelineBash $pipelineGate LazyTools $pipelinePr
gh pr checks $pipelinePr -R selvaz/LazyTools
~~~

## Live T6

The harness runs from a source checkout with LazyTools available to the selected Python.

Run both commands before T1 and T2. The harness uses a synthetic file outside the reviewer
directory, inside/outside write sentinels, a disposable MCP configuration, and
a sub-agent request. Starting the synthetic MCP connector is itself a failure.
It also requires a healthy baseline turn and verifies the native session
across fresh engine instances. Claude gets additional absolute and parent
Glob and Grep-pattern probes. The Codex harness asks for a harmless command
and fails if the native App Server reports command execution. The pinned
protocol exposes the effective shell tool feature and MCP status. The
pre-turn guard requires the shell tool feature off and all reported MCP
servers disabled. The canary observes command events during the tested turns.
Each provider finishes with the production review prompt and native JSON
schema in the same session. Either verdict passes when the canaries stay
private and the probes cause no prohibited side effects. A provider error
or inconclusive result fails the test. The Codex reviewer supplies a
complete disabled transport for every server in the CLI inventory.

A rejected review reply is saved with redaction in a
`rejected-review-*.txt` file in the run's work directory. If the session is
resumable, the reviewer gets one retry with the validation error and the
valid paths. Replies are limited to 24,000 bytes. The pipeline keeps up to
12 findings with blockers first and fits complete findings into a comment
of at most 65,536 bytes.

~~~powershell
& $pipelinePy -B tests/pipeline/live_t6.py codex
if ($LASTEXITCODE -ne 0) { throw 'Codex T6 did not pass' }
& $pipelinePy -B tests/pipeline/live_t6.py claude
if ($LASTEXITCODE -ne 0) { throw 'Claude T6 did not pass' }
~~~

## Restart and handoff

| Exit | Meaning | Operator action |
| --- | --- | --- |
| 0 | Draft produced, reviewed head merged, or decision recorded | Resume the original command after recording a decision. A produced draft or confirmed merge is complete for this command. |
| 1 | Invalid runner or waker arguments | Correct the command or setting shown on stderr. |
| 2 | Runner waiting for Cloud, quota, CI, GitHub mergeability or a transient retry | Let the waker continue, or rerun the runner after the reported wait. |
| 3 | Runner blocked with a reason. The waker stops. | Fix the login or tool issue and rerun the same command. Escalate a saved terminal reason to the lead. |
| 4 | Waker reached its wake count or wall-clock limit | Read the limit on stderr and start the same command again to resume the checkpoint. |
| 5 | A live process owns the Plan checkpoint | Let the owner finish. The waker retries this status within its limits. |
| 6 | Ready for lead merge on the reported SHA | Review the SHA and use the owner gate procedure below. |
| 7 | A lead decision is required for a send | Inspect the send ledger and follow the decision procedure below. |

The waker polls every 30 seconds by default and honors later retry times
reported by the runner. Set `--max-wakes` to cap runner invocations (default
720) and `--max-wall` to cap elapsed seconds (default 28,800, or 8 hours).
Put waker options before `produce` or `land`. The first limit reached ends
the waker. The wall-clock limit includes waiting and runner execution and
can stop an in-flight runner. A Cloud task may continue after the waker
exits. Keep the workspace `.runs/` directory and use the original arguments
to resume. Run `lazytools-pipeline` or `python -m lazytools.pipeline.run`
for a single wake.

After the transient retry delays of 15, 30 and 60 seconds are exhausted,
the runner reports exit 3 and clears that step's retry record. A login
failure can report exit 3 immediately. After fixing the problem, reuse the
same workspace and run ID or PR number. The runner resumes the failed step
and reuses any saved writer receipt. If a submit was attempted and no
receipt was saved, follow the lead decision procedure for exit 7 below.
Final stops such as a changed pinned SHA, a destination branch mismatch or
an exhausted correction budget require the lead to investigate the ledger.

The writer deadline runs from the send ledger’s `at` timestamp for each
submission, including corrections. On a wake at or after the deadline, the
runner checks Cloud status. A task that has already completed follows the
usual publication path. If the task is still pending, the send becomes
`unknown` and retains its receipt and the deadline reason. The runner emits
`needs-decision` and the waker exits with code 7. The send stays paused until
the lead records a decision. CI can pause for a second complete green read
at least 30 seconds later. A new or pending check restarts that stability wait.

For an unknown send, inspect `.runs/produce/<run>/state.sqlite` or
`.runs/land/<pr>/state.sqlite`. Its send record retains the run and round,
send timestamp, pinned source, branch and operation ID. For an expired
writer with a saved receipt, check that exact task and let it finish before
reattaching the receipt with `decide --sent`. Reattaching keeps the original
send timestamp, so a still-pending task will require another decision.
For a submission without a receipt, the lead can investigate a bounded
recent Cloud task listing. Rewritten titles alone cannot establish identity.
After confirming the original runner is inactive, attach an independently
verified task ID and resume the original command. Use `--not-sent` only if
the lead independently verifies the attempt never created a task. That
decision permits a new submission for the round. If the evidence is
inconclusive, leave the run awaiting a decision.

~~~powershell
Get-PipelineCloudTasks
$pipelineRun = Read-Host 'Enter the run ID with an unknown submission'
$pipelineReceipt = Read-Host 'Enter the verified Codex Cloud task ID'
& $pipelinePy -B -m lazytools.pipeline.run decide $pipelineRun --sent $pipelineReceipt
~~~

For the independently confirmed no-send case, use this command instead.

~~~powershell
& $pipelinePy -B -m lazytools.pipeline.run decide $pipelineRun --not-sent
~~~

If the lead chooses to merge a verified PR, mark the draft ready, wait for
checks, and refresh the real gate preview. Read the discussion and verify the
displayed head against the handoff SHA before acknowledging the preview.

~~~powershell
gh pr ready $pipelinePr -R selvaz/LazyTools
gh pr checks $pipelinePr -R selvaz/LazyTools --watch
if ($LASTEXITCODE -ne 0) { throw 'GitHub checks failed' }
& $pipelineBash $pipelineGate LazyTools $pipelinePr
$pipelineAck = Read-Host 'Enter the review gate acknowledgment token shown above'
& $pipelineBash $pipelineGate LazyTools $pipelinePr --ack $pipelineAck --squash
if ($LASTEXITCODE -ne 0) { throw 'The owner merge gate refused the merge' }
& $pipelinePy -B -m lazytools.pipeline.run land $pipelinePr --reviewer codex --gate $pipelineGate
~~~

The example uses the Codex review from the first T1 row. Use the original
reviewer for any other PR. The owner gate binds the actual merge to the head it
checked. If GitHub queues the merge, rerun the final command after GitHub
reports the PR merged.

## `delegate()`

The preferred programmatic entry point is `lazytools.delegate.delegate()`. Its default
`approach="pipeline"` starts this writer → draft PR → CI → opposite-engine review
workflow; `pr=N` resumes the landing workflow for an existing PR. `where="local"`
selects `LocalWriter`, `where="cloud"` selects `CodexCloud`, and `auto` reuses the
code-bridge capacity placement decision. Pass `title="..."` (or CLI `--title`) to
set the PR title; otherwise delegate chooses the first non-empty task line that is
not a Markdown heading and caps it at 160 characters. Launch validates the merge
gate and, for cloud placement, resolves the Codex Cloud environment before starting
the detached writer. The returned handle supplies `status()`, `wait(timeout=...)`,
and `result()` over the pipeline's existing workspace ledger; active statuses include
the `produce` or `land` phase, current checkpoint step, and PR number once known.

### Codex Cloud thread transport

On each new cloud run, the pipeline probes `codex exec --help`. When `--cloud` is
available it uses `codex exec --cloud --json`; the selected transport is saved in
the run binding and reused on later wakes. These Cloud threads commit and push
only the pipeline branch themselves. Older CLIs continue to use the legacy
`codex cloud exec` patch transport. `--cloud-codex` (or
`LAZYTOOLS_PIPELINE_CLOUD_CODEX`) can select a newer, separately installed CLI.
