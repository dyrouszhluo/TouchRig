# Production verifier and iOS store adapter

The optional reference adapters under `tools/delivery-adapters` implement the [release delivery interfaces](delivery.md). The verifier runs administrator-selected AppLoop scenarios against the reviewed snapshot. The distributor supports one iOS app, one manually managed internal TestFlight group, and App Store release after Apple approval. The optional [Google Play distributor](google-play.md) uses the same interface for signed Android App Bundles.

## Install on the release host

Use the dedicated release account and reviewed build environment described in [release delivery](delivery.md). Administrator adapter files, interpreters and installed dependencies must be controlled by the administrator and outside the release project. The account and machine running approved build code are the trust boundary. Give access to this account only to people authorized to release this app. Keep store credentials out of the project, adapter arguments, and AppLoop evidence.

1. Create two administrator-owned directories, such as `/private/etc/apploop/adapters/my-app/verify` and `/private/etc/apploop/adapters/my-app/distribute`. Install one copy of `adapter.py` as an executable in each directory and install `app_store.rb` beside the distributor. Files and canonical path ancestors must be root-owned and protected from group or other writes.
2. Save the corresponding policy below as `adapter.json` beside each executable. Replace all example values. Put the SHA-256 of that exact file in the installed copy's `POLICY_SHA256` constant. For the distributor put the SHA-256 of the installed Ruby worker in `WORKER_SHA256`. Use `/usr/bin/shasum -a 256 /absolute/file` to obtain each pin. The checked-in copies are disabled. Changing the policy or worker requires updating the executable's pins and creating a new AppLoop plan.
3. Provision the pinned fastlane release and its dependencies in a dedicated root-owned Ruby gem directory. The example uses fastlane 2.243.0 and Ruby 3.3 or newer. Protect the entire Ruby and gem installations from modification by the release account. Use a team API key for the configured App Store Connect issuer with the permissions needed to upload, manage internal TestFlight groups, and submit for review. Give the release account read access to the administrator-owned fastlane key JSON, for example through a dedicated group with mode `0640`. [fastlane package](https://rubygems.org/gems/fastlane/versions/2.243.0) · [fastlane API key JSON](https://docs.fastlane.tools/app-store-connect-api/#using-fastlane-api-key-json-file)
4. Create separate owner-only evidence and ledger directories for the release account. Run the installed distributor once as that account with `init-ledger`. Keep that original SQLite ledger across releases, outages and upgrades. Use one release host and one ledger for each app. Protect its private files and persist them across host restarts. Coordinate a migration with the previous host offline and the full ledger intact. Keep no parallel upload or distribution workflow for the configured app.
5. Configure the installed paths as `verifier` and `distributor` in the app's `production` delivery profile. Keep the bundle ID, destination, and certificate SHA-256 aligned with the adapter policies. Allow enough profile time for the verifier's entire scenario suite and for the distributor's preflight, upload or submission, and confirmation calls.

### Candidate verifier policy

```json
{
  "kind": "verifier",
  "platform": "ios",
  "bundleId": "dev.touchrig.westieclass",
  "apploop": "/private/opt/apploop/bin/apploop",
  "evidence": "/Users/release/apploop-evidence/my-app",
  "scenarioTimeout": 600,
  "scenarios": {
    "lesson-retry": ["foreground UI"]
  },
  "specDigests": {
    "lesson-retry": "<reviewed lesson-retry specDigest>"
  },
  "candidate": {
    "maxAgeSeconds": 7200,
    "release": {
      "executable": "/private/opt/apploop/runtime/tools/delivery-adapters/ios-release-probe",
      "executableSha256": "<sha256 of installed release probe>",
      "check": "startup",
      "checks": ["startup"],
      "timeoutSeconds": 600,
      "settings": {"project": "WestieClass.xcodeproj", "scheme": "WestieClass", "visible": "homeTitle"}
    },
    "journey": {
      "executable": "/private/etc/apploop/adapters/my-app/verify/journey-probe",
      "executableSha256": "<sha256 of installed journey probe>",
      "check": "lesson-journey",
      "checks": ["resume-lesson"],
      "timeoutSeconds": 600,
      "settings": {"name": "lesson-recovery", "specSha256": "<reviewed journey fixture digest>"}
    },
    "physical": {
      "executable": "/private/etc/apploop/adapters/my-app/verify/device-probe",
      "executableSha256": "<sha256 of installed physical probe>",
      "check": "phone-test-plan",
      "checks": ["device-cold-start"],
      "timeoutSeconds": 600,
      "settings": {"testPlan": "CandidateDevice", "deviceAlias": "release-phone"}
    }
  }
}
```

Use the scenario and assertion names from the reviewed project. The verifier runs each scenario fresh against a separate copy of the reviewed snapshot through the installed CLI. It checks the scenario identity, exit status, assertion results and cleanup. `offline-check` is excluded. A candidate must include at least one pinned smoke specification. The verifier retains the review, policy and suite commitments alongside the raw reports in its evidence directory. `maxAgeSeconds` starts when verification begins, with a maximum of seven days. Set it above the expected duration of the complete verification suite.

For iOS Release startup, point the verifier at `tools/delivery-adapters/ios-release-probe` within a root-controlled runtime installation that includes `apploop` and `providers`. Use the same project and scheme as the delivery profile. The example journey and device executables represent app-specific administrator integrations. Configure them for the independently reviewed journey, authorized device and required checks for the app. If a required probe is unavailable, the signing stage stays blocked. The iOS probe can directly check Release startup on the simulator while a physical test slot is unavailable.

Every installed probe runs as `PROBE verify SNAPSHOT REQUEST.json` from a new private directory. The request contains the full `review`, `policySha256`, `kind`, policy-selected `check` and `settings`, and a new `requestId`. Build and run against that snapshot with clean build and device state. Bind the report to the actual tested app digest and a fingerprint of its toolchain, dependencies and target environment. The verifier supplies a private AppLoop home and pins the probe executable bytes.

The probe returns a bounded JSON object with the matching `requestId`, `outcome`, `exitCode`, `cleanup`, `configuration`, `layer`, `fresh`, `replayed`, `appDigest`, `environmentDigest`, `checks` and `failure`. Each check is `{ "name": "startup", "passed": true }` or another required check name. A passing report uses `outcome: "passed"`, integer `exitCode: 0`, `cleanup: "complete"`, `fresh: true`, `replayed: false` and `failure: null`. An iOS Release startup report uses `configuration: "Release-iphonesimulator"`, `layer: "simulator"` and `debugBridge: false`. A physical proof uses `Release-iphoneos` and `physical`. An iOS journey proof uses `Debug-iphonesimulator` and `simulator`. A structured failed probe response can report `failure: { "code": "APP_CRASHED" }` using process exit zero so the gate can retain that reason.

A journey wrapper can start an isolated RuntimeKit target built from the snapshot, check the independent journey definition, run `journey run` with a new request, check all expected assertions, and reset and stop the target. A physical wrapper can use an authorized developer-mode device and reviewed physical XCTest plan with fresh build provenance, required hardware assertions and verified cleanup. The existing `journey run` and `physical test` responses lack some candidate proof fields. [Journey runner](journey.md) · [Physical XCTest](physical.md)

Run `ci/check-candidate.sh PROJECT PRODUCTION_PROFILE` at the reviewed clean HEAD. This entry point creates the plan and verifies the candidate, using the same gate as `delivery verify`. Its JSON output can be stored with the CI job. [CI usage](../ci/README.md)

#### Require a registered Mac Runner

Add a `runner` object under `candidate` when the policy requires independent execution on the registered Mac. Use `checkout` for the absolute client registration path, `clientHome` for the dedicated private home containing `.apploop-admin/runner`, `projectId` and `profile` for the administrator-approved route, `scenario` for one of the pinned local smoke suites, and `timeoutSeconds` for its terminal report deadline. The verifier submits a new request at the reviewed commit, polls the report and compares the spec, source digest and ordered driver sequence with local scenario evidence. A truncated report or incomplete cleanup blocks the gate. [Mac Runner registration](mac-runner.md)

#### Migrating a smoke policy

Starting with 0.4.0-rc.5, pin each project UI smoke suite and `ios-smoke` separately.
Use the exact 64-character lowercase `acceptance.specDigest` from a reviewed,
fresh run of that scenario on the trusted baseline. Review the ordered actions,
identifiers and expected behavior independently. Retain the pin in the
administrator policy outside the tested branch. Do not derive a replacement pin
from the candidate under review. Leave non-smoke suites out of `specDigests`.

The verifier checks the pin, assertion count, ordered IDs, allowed driver
transitions, measured build provenance and non-replayed execution. Missing
or legacy smoke evidence fails closed. Formatting changes do not require
a new pin. When intent changes, separately review the new specification,
recompute the policy pin, install the reviewed adapter and create a new plan.
Existing non-smoke suites can keep their assertion-name policies. A Debug
simulator result alone does not verify the signed product or store availability.

### Distributor policy

```json
{
  "kind": "app-store-connect",
  "bundleId": "com.example.myapp",
  "destination": "example-ios-app-store",
  "certificateSha256": "REPLACE_WITH_THE_PROFILE_CERTIFICATE_SHA256",
  "issuerId": "REPLACE_WITH_THE_TEAM_KEY_ISSUER_ID",
  "appId": "1234567890",
  "betaGroupId": "REPLACE_WITH_THE_INTERNAL_TESTFLIGHT_GROUP_RESOURCE_ID",
  "ruby": "/private/opt/ruby/bin/ruby",
  "gemHome": "/private/opt/apploop-store-gems",
  "fastlaneVersion": "2.243.0",
  "apiKey": "/private/etc/apploop/credentials/example-app-api-key.json",
  "ledger": "/Users/release/apploop-store-ledger/my-app",
  "storeTimeout": 900
}
```

The configured App Store Connect app and TestFlight group must already exist. Disable automatic TestFlight distribution for this app and use a manually assigned internal tester group. Prepare the iOS App Store version with the exact IPA marketing version, App Review metadata, compliance declarations, territory availability and **Automatically release this version**. The adapter selects the verified build and submits just that version. Keep manual, scheduled, and phased releases in a separate distribution workflow. [Internal TestFlight groups](https://developer.apple.com/help/app-store-connect/test-a-beta-version/add-internal-testers/) · [Submit an app](https://developer.apple.com/help/app-store-connect/manage-submissions-to-app-review/submit-an-app/) · [Review submissions API](https://developer.apple.com/documentation/appstoreconnectapi/review-submissions)

## Execute and reconcile

Use AppLoop's local full-digest approval for each of `sign`, `upload`, `beta`, and `publish`, in order. A publish approval authorizes both submission for Apple review and the automatic public release after Apple approval.

| Stage | Writes | Receipt recorded after |
| --- | --- | --- |
| `upload` | Uploads the approved IPA via fastlane Pilot with distribution skipped. | The transporter acknowledges the upload and App Store Connect reports a valid processed build with the exact app, platform, marketing version and build number. |
| `beta` | Adds the previously recorded build to the pinned internal group. | App Store Connect shows the exact build in the group and enabled for internal testing. |
| `publish` | Selects the previously distributed build and submits its prepared version for review. | App Store Connect reports the exact version and build as ready for distribution. |

The adapter independently checks the IPA's SHA-256, bundle identifier, version, and build number, and ties subsequent stages to the preceding ledger receipt. An approved attempt is recorded before a store write. The upload preflight checks both build uploads and processed builds for that version and build number. A completed receipt is stable across repeated lookups. [Pilot upload options](https://docs.fastlane.tools/actions/pilot/) · [Build uploads](https://developer.apple.com/documentation/appstoreconnectapi/get-v1-apps-_id_-builduploads) · [Build and tester APIs](https://developer.apple.com/documentation/appstoreconnectapi/builds) · [App and submission statuses](https://developer.apple.com/help/app-store-connect/reference/app-information/app-and-submission-statuses/)

While Apple processes a build or reviews a submission, run `delivery reconcile` for the attempted stage. Read-only confirmation can record a receipt after an approval expires. An upload without a durable transporter acknowledgment stays pending, even when Apple later shows the same version and build number. Apple can show the build identity without proving which bytes were uploaded. A rejected or partially prepared review also needs operator investigation in App Store Connect. Preserve the adapter ledger and AppLoop state while investigating. Any replacement binary requires a new build number, verified plan, and approvals. Resolve any unfinished review in App Store Connect before releasing a replacement version. [Timeout reconciliation](reconciliation.md)

Run the offline checks with `python3 -m unittest discover -s tests -p 'test_store_adapter.py' -v`. The tests use synthetic IPAs, an offline verifier executable, and fixture store responses. Live App Store Connect operations require a separately configured release host and store account.
