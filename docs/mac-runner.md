# Approved Mac runner

AppLoop can submit a registered scenario at a reviewed Git commit to an administrator-operated Mac. The checkout, AppLoop state and temporary directory are isolated per job. Profiles share an exclusive lease pool on the receiver. The transport sends a small JSON request and returns bounded job metadata and assertion results.

Run AppLoop under a dedicated account on a separate trusted Mac or VM. Reviewed Xcode projects can execute build phases, run programs and access files or services available to the account. A dedicated checkout provides workspace isolation only. Keep signing credentials, personal data and production credentials off the receiver. Register sources and scenarios that have been reviewed for the receiver's resources and environment.

## Administrator configuration

Install AppLoop on the client and Mac. Each account reads its own `~/.apploop-admin/runner` directory. The account must own both `.apploop-admin` and `runner`, along with the files it uses there. Directories and files must have group and other write access disabled. Keep them outside all registered worktrees. The default is to deny requests without a registration. `APPLOOP_HOME` controls local AppLoop state and does not select runner configurations.

On the receiver, store `receiver.json` with a bare, locally provisioned repository and explicit commit, scenario and profile lists. Replace the example repository and SHA with reviewed values. Keep the repository outside the job account's project workspaces and maintain it by an administrator-controlled process. The receiver fetches an exact SHA-1 commit from this registered local repository. It does not fetch from the network or update a branch.

```json
{
  "version": 1,
  "projects": {
    "demo": {
      "repository": "/Users/runner/sources/demo.git",
      "profiles": {
        "preview": {
          "commits": ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
          "scenarios": ["offline-check"],
          "resources": ["runner-slot-1"],
          "timeoutSeconds": 600
        }
      }
    }
  }
}
```

Use the same resource identifier in profiles that share a Mac slot or simulator. Exclusive leases are acquired together before checkout. The default scenario deadline is 600 seconds, configurable from 5 to 7200 seconds. Cancellation and this deadline are cooperative. Git subprocesses also have individual timeouts.

On the client, register the absolute path of the local project, its public identifier and its permitted transport profiles in `client.json`. For SSH, use an administrator-maintained `ssh_config` in the same directory with an alias, host, user, key file and pinned host keys. The client disables forwarding and prompts and requires strict host-key checking. Use an account and key dedicated to the receiver, with the server forcing a fixed absolute AppLoop launcher command ending in `runner-receive`. Restrict the key and account from interactive login and forwarding. One receiver account represents one trust domain. Its callers can use registries and query known job IDs in that domain.

```json
{
  "version": 1,
  "projects": {
    "demo": {
      "path": "/Users/developer/work/demo",
      "profiles": {
        "preview": {"transport": "ssh", "alias": "approved-mac"}
      }
    }
  }
}
```

For authorized local operation, use `{"transport":"local","trust":"local-only","launcher":"/absolute/path/to/bin/apploop"}` as the profile. The launcher must be owned by the account, executable and outside the project. The client runs it with the fixed `runner-receive` subcommand. Keep the client profile pointed at the same receiver while collecting outstanding jobs.

## Operations

| CLI subcommand | MCP tool | Arguments |
| --- | --- | --- |
| `runner submit` | `apploop_runner_submit` | `projectId`, `profile`, `commit`, `scenario`, `requestId` |
| `runner status` | `apploop_runner_status` | `jobId` |
| `runner report` | `apploop_runner_report` | `jobId` |
| `runner cancel` | `apploop_runner_cancel` | `jobId` |

Example submission and report retrieval:

```sh
bin/apploop --project /Users/developer/work/demo runner submit \
  --project-id demo --profile preview --commit "$REVIEWED_COMMIT" \
  --scenario offline-check --request-id check-1 --json
bin/apploop --project /Users/developer/work/demo runner report --job-id "$JOB_ID" --json
```

Submit the full lowercase commit ID at the HEAD of the clean registered project. Use the same request ID and arguments to recover from an interrupted submission. Identical submissions return the original job. Changing the profile, commit or scenario for a request ID already used by that project returns `RUNNER_REQUEST_CONFLICT`. Use a fresh request ID to run again, including after contention. Job queries use the AppLoop state for the submitting project.

Submission returns a job ID immediately. Read the report after the job reaches a terminal state. While pending, the report has `evidence: null`. A final exit code of 0 means the scenario passed, 1 means an assertion failed, 3 means unavailable and 4 means execution failed or was cancelled. Configuration and input errors use exit 2. `offline-check` covers only the local synthetic login and redaction checks. It does not establish Xcode build or simulator behavior.

Report evidence retains the first 100 assertion outcomes by ordinal. `assertionCount` is the total and `truncated` flags omitted outcomes. When available, `failure` carries a stable code, the original scenario `step`, a one-based `assertionIndex` and an opaque `assertionId`. A foreground check can make step 11 correspond to assertion 12. The first failing index survives truncation. The client and receiver both limit diagnostic fields to recognized values. Crash summaries may include signal, exception family, architecture, symbolication status and frame count. Legacy reports lack some of these fields. A `project state --profile runner` query only reads stored job references. Use `runner report` explicitly to contact the registered host. Raw logs, paths and build artifacts stay on the receiver and are not part of the protocol. Under normal completion or cooperative cancellation, the runner deletes the checkout and job state directory used for execution and releases the lease. Job summaries remain available. If the worker dies, a later status, report, cancel or identical submission removes the workspace and marks the job unavailable with incomplete cleanup. The pool reclaims a lost worker's lease after its TTL. Inspect receiver resources after a hard stop before admitting new jobs if a simulator test may have left a device running. There is no automatic workspace sweep or service restart across unqueried jobs.

## Local integration check

For a measured smoke suite, a complete passing report can include a bounded `candidate` evidence projection with the specification, source, app, environment and ordered-driver digests. A production candidate policy can require a new registered Runner execution and match this projection to its local scenario. [Candidate policy](store-adapters.md#require-a-registered-mac-runner)

Run `python3 -m unittest discover -s tests -p 'test_mac_runner.py' -v` from AppLoop. The fixture creates a temporary bare Git repository, administrator registry and runner state, then calls a real local stdio receiver for `offline-check`. It also tests lease contention, denied input, replay, cancellation state and worker-loss reconciliation. No external SSH connections or devices are used.


For a real local iOS build, run `python3 -B integration/mac_runner/check_ios.py`.
It creates a temporary repository from ScanLogin, registers its exact HEAD in
an isolated client and receiver, submits `ios-smoke` twice with one request ID
and checks the job's foreground assertion and workspace cleanup. This test
uses a disposable iOS Simulator and local stdio, with no SSH connection.

The [SSH loopback check](../integration/mac_runner/ssh-check.md) exercises OpenSSH with temporary keys, the real receiver, replay, and rejection of a changed host key.
