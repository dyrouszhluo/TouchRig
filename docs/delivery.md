# Release delivery

AppLoop releases one reviewed Git commit per delivery plan. The current checkout must be at that exact commit with a clean index and worktree. Each verification and signing invocation reconstructs the snapshot from Git blobs in a private temporary directory. Working-tree files, even ignored ones, never enter the build directory. The snapshot rejects symlinks, submodules, and archive attributes that change or omit tracked content.

## Review and execute a stage

```sh
apploop --project "$PROJECT" delivery plan --profile "$PROFILE" --commit "$(git -C "$PROJECT" rev-parse HEAD)" --json
apploop --project "$PROJECT" delivery verify --delivery-id "$DELIVERY_ID" --json
apploop --project "$PROJECT" delivery status --delivery-id "$DELIVERY_ID" --json
apploop --project "$PROJECT" delivery approve --delivery-id "$DELIVERY_ID" --stage sign --digest "$REVIEW_DIGEST"
apploop --project "$PROJECT" delivery execute --delivery-id "$DELIVERY_ID" --stage sign --json
```

Use the current `reviewDigest` for each stage in order. A person enters that full digest in a local terminal to authorize the stage. Approvals expire after 24 hours. Signing grants permission to produce a local artifact. Upload, beta distribution, and public release each require their own approval after the preceding stage completes. A runner or MCP client can request a stage after its local approval. The approval command is exclusive to the CLI.

Production signing requires current scenario, journey, physical-device and Release startup evidence. `releaseEligible` reports whether candidate evidence is current for signing review. The stage status separately reports approval. When evidence expires, signing blocks until `delivery verify` completes against a fresh snapshot and an operator approves the new digest. [Candidate verifier policy](store-adapters.md#candidate-verifier-policy)

The report shows the Git commit and tree, profile fingerprint, test evidence fingerprint, signing certificate fingerprint, artifact SHA-256, distribution keys, and receipt digests. Signed IPA, AAB, and APK files remain under `delivery/<deliveryId>/release.<suffix>` inside the project's private AppLoop state directory. Adapter stdout is used for bounded JSON protocol results. Child stderr and raw receipts are excluded from reports.

If distribution loses the response, the same stage invocation asks the administrator adapter to look up the previous idempotency key. It can submit again with that same key only when the adapter authoritatively returns `absent`. A confirmed receipt completes the release stage. Keep the release state directory between runs for the local operation journal.

## Administrator configuration

The Mac release account needs a reviewed repository and dedicated release runner. AppLoop uses private scratch paths, a minimal environment, fixed build arguments, and tool timeouts. Xcode and Gradle execute code from the reviewed commit, so the runner account and machine are the trust boundary for that code. Use a dedicated account or VM for production and keep store credentials available only to the administrator's distribution adapter. Restrict write access to AppLoop's release state to the local release account. Access to that account outside the CLI and MCP grants access to its files.

Install a root-owned configuration at `/private/etc/apploop/delivery.json` with a `profiles` object keyed by profile name. Configure each profile for an exact, canonical repository path. Administrator files and their parent directories must be root-owned and protected from group or other writes. Administrator executables and pinned configuration files live outside the project. There is no environment variable, MCP argument, or project setting that overrides the profile location.

Every profile includes `project`, `mode` (`production` or `sandbox`), `platform` (`ios` or `android`), `destination` (a stable, globally distinct label per store destination), `bundleId`, `certificateSha256`, absolute `verifier` and `distributor` paths, and optional `timeout` seconds (default 1200). Use simple letters, digits, periods, hyphens or underscores in profile, destination, app and scheme identifiers. Profile, verifier, signer, and other configured-file changes require a fresh plan and evidence. The code checks the administrator's app ID and signing certificate pin independently of the adapter.

Production profiles also require `candidatePolicySha256`. For the reference adapter, use the SHA-256 of the exact policy file bytes, which must also match the installed adapter's `POLICY_SHA256`. Updating the policy produces a different delivery plan.

- **iOS production** uses absolute `xcodebuild`, repository-relative `xcodeProject`, `scheme`, `teamId`, `xcodeSigningCertificate` (uppercase SHA-1 selector accepted by Xcode), `provisioningProfiles` (a dictionary from executable bundle ID to installed profile UUID), and `provisioningFiles` (absolute paths to root-owned App Store profiles). For multiple executables the reviewed Xcode project specifies the per-target manual provisioning assignments. Install the distribution identity in the release account's signing keychain. AppLoop runs a clean Release device archive, inspects the archive, exports locally with manual App Store distribution signing, and verifies the signed IPA again. Xcode package versions must be locked. AppLoop never asks Xcode to upload or to update provisioning.
- **Android production** uses an absolute administrator `gradle` launcher, optional `gradleProject`, a relative `gradleOutput` within the snapshot and `artifactKind` of `aab` or `apk`. AppLoop runs a clean `bundleRelease` or `assembleRelease` using an isolated offline Gradle cache. The administrator launcher can seed reviewed packages and provision the Android SDK and signing environment. Ensure the designated output is signed with the configured release identity. For APK, configure absolute `apksigner` and `aapt2`. For AAB, configure the absolute `java`, `bundletool` JAR, `keytool`, `jarsigner`, and verification `androidTrustStore` paths. AppLoop imports only the known output of that verified snapshot build.
- **Sandbox** additionally uses an absolute `signer`. The verifier, signer and distribution subprocesses run with macOS network denial. Sandbox artifacts and receipt keys are marked as sandbox and cannot satisfy a production release approval.

Artifact inspection checks known bridge and injection markers, common credential formats, signature verification, and platform development or debugging flags. Native platform verification and test suites still cover their own respective checks. Inspection is heuristic for embedded secrets and cannot prove the absence of arbitrary obfuscated values.

Bridge name checks recognize complete names and known symbols, including Swift module identifiers, so product names such as `AppLoopPencilPad` do not trigger a prefix match. Inspection also covers nested files and archive entries, injection switches, and credential material.

## Reference adapters

The [App Store Connect adapter](store-adapters.md) supports iOS uploads, internal TestFlight distribution and submission for review with automatic release. The [Google Play adapter](google-play.md) handles Android App Bundles, a single internal track and a production track. Use separate administrator-controlled installations and the matching destination. [Local APK and AAB checks](../integration/delivery/README.md) use a disposable certificate. The [offline Gradle probe](../integration/delivery/gradle-release.md) builds and signs a fresh App Bundle in isolation. Both checks run without a store connection.

## Adapter interfaces

Use a fixed administrator executable for each adapter. Place any interpreter and credentials under the administrator's own control. Return the documented JSON object on standard output, with exit code zero for a valid response.

- `verifier verify SNAPSHOT REVIEW.json` runs the administrator-approved suite against the supplied snapshot. Return `{"outcome":"passed","exitCode":0,"commit":"…","tree":"…","tests":4,"reportSha256":"…","candidate":{…}}` after a successful production run. The version 1 `candidate` echoes the review's `deliveryId`, `verificationId`, `commit`, `tree`, `profileDigest` and `buildConfiguration`, and contains `policySha256` matching the policy pin, integer epoch `verifiedAt` and `expiresAt`, and `proofs`. Each required key `scenario`, `journey`, `physical` and `release` has its own `reportSha256` and positive integer `checks`. Include `runner` if required by policy. The top-level `tests` counts all required checks. Retain raw reports in the administrator's evidence store. Sandbox uses the response without `candidate`.
- `signer build SNAPSHOT REVIEW.json OUTPUT` and `signer verify REVIEW.json OUTPUT` apply only to sandbox. Verification returns `{"valid":true,"fingerprint":"…"}` for the matching synthetic signer.
- `distributor lookup REQUEST.json` and `distributor submit REQUEST.json ARTIFACT` use the `key`, `stage`, `sha256`, `bundleId`, and `destination` in the request. Check the artifact digest before submitting and enforce the account and destination in the adapter. For beta and publish, use `previousKey` to resolve the preceding receipt for that exact artifact. Return `{"state":"succeeded","key":"…","receipt":"…"}`, `{"state":"pending","key":"…"}`, or `{"state":"absent","key":"…"}`. Use `absent` only if the service confirms an operation with that key can be submitted safely. Enforce downstream idempotency, including races and outages. If absence cannot be proved, retain the service-side reservation and return `pending`.

Run the offline acceptance suite on macOS with `python3 -m unittest discover -s tests -p 'test_delivery*.py' -v`. It exercises synthetic signing, staged and declined approvals, redacted reports, tampering, and an ambiguous upload reconciled without a second submission. The production archive/export, Gradle signing and store paths require an administrator-configured release host.

On the integrated CLI, run `python3 integration/delivery/cli_smoke.py` to exercise the same offline adapters with real terminal approval prompts. The smoke runner creates its own temporary state and fixtures.
