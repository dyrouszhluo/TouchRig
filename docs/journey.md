# Cross-platform RuntimeKit journeys

A journey runs the same ordered business actions and checks on an iOS RuntimeKit session, an Android RuntimeKit app, or both. It reads app-registered Debug observations. The bundled `runtime-login` journey uses the Input Lab and Android Lab to check reset state, sign-in, route changes, mocked and unmocked profile requests, switching aliases, and sign-out.

The bundled [runtime-recovery](../examples/journeys/runtime-recovery.json) journey adds 11 steps and 45 checks. It observes HTTP 500 and timeout responses in the app, expires the account, signs in again and checks that a second account does not inherit the previous result. The timeout is a deterministic RuntimeKit result. No external service or wall-clock delay is involved.

## Run the bundled journey

Start the iOS Input Lab with `bin/apploop --json session start --demo`. Save the returned session ID and wait until `bin/apploop --json session status "$IOS_SESSION_ID"` reports `running`.

Build the [Android Lab Debug APK](../examples/android-lab/README.md), then choose a device with [AppLoop’s Android tools](android.md). Install the Debug APK and launch `dev.apploop.androidlab/.MainActivity` with `android start --runtime`, passing the selected serial and lease. An existing Android device can instead be selected with its explicit serial and `allowDevice: true`. Use the same project and AppLoop home for all commands.

From the AppLoop checkout, pass the selected targets as JSON objects. Either object can be omitted to run on one platform.

```sh
bin/apploop --json journey list

ios_target="{\"sessionId\":\"$IOS_SESSION_ID\"}"
android_target="{\"serial\":\"$ANDROID_SERIAL\",\"leaseId\":\"$ANDROID_LEASE_ID\",\"package\":\"dev.apploop.androidlab\"}"

APPLOOP_JOURNEY_EVIDENCE=journey-result.json \
  ci/check-journey.sh --ios "$ios_target" --android "$android_target"
```

The CI helper chooses a fresh request ID, invokes `journey run --bundled --name runtime-login`, and propagates its exit code. Run it with `--project /path/to/project` when targeting sessions and leases owned by another project. Use `bin/apploop --json journey run` directly to select a project journey or control the request ID. The MCP tools are `apploop_journey_list` and `apploop_journey_run`.

## Define a project journey

Save a UTF-8 JSON file under `apploop/journeys/<name>.json` in the project. Use a name with at most 64 lowercase ASCII letters, digits, or hyphens, starting with a letter or digit. Omit `--bundled` when selecting that name. Files must be regular files, up to 32 KiB, with unique JSON keys. The directory and file paths cannot traverse symbolic links.

```json
{
  "version": 1,
  "steps": [
    {
      "id": "open-profile",
      "operation": "perform",
      "params": {"name": "route", "args": {"route": "profile"}},
      "expect": {
        "route": "profile",
        "events": [{"name": "route.changed", "fields": {"route": "profile"}}]
      }
    }
  ]
}
```

Use 1 to 32 steps with unique IDs in the journey name format. Each step calls `inspect`, `perform`, or `mock` and has at least one assertion. `perform` takes an app-registered action name and optional symbolic arguments. `mock` takes an app-registered endpoint and one of `success`, `http-500`, `timeout`, or `clear`. An omitted `params` maps to an empty object.

| Assertion | Required evidence |
| --- | --- |
| `login` | Exact `status` and/or projected `alias`. Use `null` to require no projected alias. |
| `route` | Exact registered route symbol. |
| `storage` | Exact boolean, integer, or symbol for each named field. |
| `network` | Exact `outcome`, `hits`, and/or `misses` for each named endpoint. Use `null` for a cleared outcome. Counters are absolute since setup reset. |
| `events` | Each assertion matches an event with a sequence after the previous step. Supply a shared `name` or map `{"ios":"…","android":"…"}`, plus optional exact `level` and matching `fields`. |

The runner consumes the RuntimeKit snapshot returned by each operation. A missing required field, invalid snapshot, or previously observed event fails its check. The app must publish required observations before returning the operation receipt. Register synthetic aliases and symbolic values for app-specific assertions.

## Reset, failures, and receipts

Each target starts with a RuntimeKit `reset`. Use dedicated Debug test data because reset clears registered mock state and logs and runs the app’s reset handler. After a confirmed setup reset, the runner attempts a second reset on both success and failure. Journey execution stops at the first failing step on each target and continues independently on the other. The caller owns the session, app, and device lifecycle.

JSON evidence contains the outcome for every selected target, attempted step IDs, passed or failed checks, matched event sequences, and cleanup status. It excludes action arguments, snapshot values, transport messages, and device identifiers. Exit code `0` means all targets passed including cleanup. A failed assertion returns `1`, invalid arguments or request conflicts return `2`, an unavailable target or capability returns `3`, and execution or evidence errors return `4`. The runner returns the highest exit code across the selected targets.

The project retains a private receipt keyed by `--request-id`. Reusing the ID with identical targets and a matching definition returns historical evidence with `replayed: true` and does not contact the apps. Changed inputs conflict. Use a fresh ID to check live targets after an interrupted run, a device recovery, or a config edit. Requests within a run use distinct IDs for setup, each step, and cleanup. Avoid concurrent use of the same fixture outside the journey runner while its assertions are running.
