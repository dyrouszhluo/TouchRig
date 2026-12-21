# Production verifier and iOS store adapter

The optional reference adapters under `tools/delivery-adapters` implement the [release delivery interfaces](delivery.md). The verifier runs administrator-selected AppLoop scenarios against the reviewed snapshot. The distributor supports one iOS app, one manually managed internal TestFlight group, and App Store release after Apple approval. The optional [Google Play distributor](google-play.md) uses the same interface for signed Android App Bundles.

## Install on the release host

Use the dedicated release account and reviewed build environment described in [release delivery](delivery.md). Administrator adapter files, interpreters and installed dependencies must be controlled by the administrator and outside the release project. The account and machine running approved build code are the trust boundary. Give access to this account only to people authorized to release this app. Keep store credentials out of the project, adapter arguments, and AppLoop evidence.

1. Create two administrator-owned directories, such as `/private/etc/apploop/adapters/my-app/verify` and `/private/etc/apploop/adapters/my-app/distribute`. Install one copy of `adapter.py` as an executable in each directory and install `app_store.rb` beside the distributor. Files and canonical path ancestors must be root-owned and protected from group or other writes.
2. Save the corresponding policy below as `adapter.json` beside each executable. Replace all example values. Put the SHA-256 of that exact file in the installed copy's `POLICY_SHA256` constant. For the distributor put the SHA-256 of the installed Ruby worker in `WORKER_SHA256`. Use `/usr/bin/shasum -a 256 /absolute/file` to obtain each pin. The checked-in copies are disabled. Changing the policy or worker requires updating the executable's pins and creating a new AppLoop plan.
3. Provision the pinned fastlane release and its dependencies in a dedicated root-owned Ruby gem directory. The example uses fastlane 2.243.0 and Ruby 3.3 or newer. Protect the entire Ruby and gem installations from modification by the release account. Use a team API key for the configured App Store Connect issuer with the permissions needed to upload, manage internal TestFlight groups, and submit for review. Give the release account read access to the administrator-owned fastlane key JSON, for example through a dedicated group with mode `0640`. [fastlane package](https://rubygems.org/gems/fastlane/versions/2.243.0) · [fastlane API key JSON](https://docs.fastlane.tools/app-store-connect-api/#using-fastlane-api-key-json-file)
4. Create separate owner-only evidence and ledger directories for the release account. Run the installed distributor once as that account with `init-ledger`. Keep that original SQLite ledger across releases, outages and upgrades. Use one release host and one ledger for each app. Protect its private files and persist them across host restarts. Coordinate a migration with the previous host offline and the full ledger intact. Keep no parallel upload or distribution workflow for the configured app.
5. Configure the installed paths as `verifier` and `distributor` in the app's `production` delivery profile. Keep the bundle ID, destination, and certificate SHA-256 aligned with the adapter policies. Allow enough profile time for the verifier's entire scenario suite and for the distributor's preflight, upload or submission, and confirmation calls.

### Verifier policy

```json
{
  "kind": "verifier",
  "platform": "ios",
  "bundleId": "com.example.myapp",
  "apploop": "/private/opt/apploop/bin/apploop",
  "evidence": "/Users/release/apploop-evidence/my-app",
  "scenarioTimeout": 600,
  "scenarios": {
    "ios-smoke": ["foreground UI"],
    "sign-in": ["step 1 visible"]
  },
  "specDigests": {
    "ios-smoke": "<reviewed ios-smoke specDigest>",
    "sign-in": "<reviewed sign-in specDigest>"
  }
}
```

Use actual scenario and report assertion names from the installed AppLoop and reviewed project. Name the assertions required for each scenario, and include the acceptance scenarios specific to the app. The synthetic `offline-check` scenario cannot satisfy this production verifier. Each scenario runs fresh against the supplied snapshot through the installed CLI. The verifier checks the scenario identity, exit status, assertion results, and cleanup. It retains the reports alongside the review manifest and policy fingerprint under a content-addressed filename and reports the file's SHA-256 and the number of required assertions to AppLoop.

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

While Apple processes a build or reviews a submission, re-run the same approved AppLoop stage to reconcile. If approval has expired, re-enter the current stage's digest locally. An upload without a durable transporter acknowledgment stays pending, even when Apple later shows the same version and build number. Apple can show the build identity without proving which bytes were uploaded. A rejected or partially prepared review also needs operator investigation in App Store Connect. Preserve the adapter ledger and AppLoop state while investigating. Any replacement binary requires a new build number, verified plan, and approvals. Resolve any unfinished review in App Store Connect before releasing a replacement version.

Run the offline checks with `python3 -m unittest discover -s tests -p 'test_store_adapter.py' -v`. The tests use synthetic IPAs, an offline verifier executable, and fixture store responses. Live App Store Connect operations require a separately configured release host and store account.
