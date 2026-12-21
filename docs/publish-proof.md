# Verify internal distribution before publishing

After a production beta receipt is recorded, use a physical device and an authorized test account to install the exact candidate from the internal channel. Exercise both a fresh install and an upgrade from a lower store version with saved progress. Each run must cover startup, a critical path, permission denial and recovery. Verify current screenshots, metadata, review notes, privacy statement and permission disclosure. The owner responsible for the factual and legal statements records confirmation for the materials that were checked.

1. Run `apploop --project "$PROJECT" delivery verify-publish --delivery-id "$ID"`.
2. If `stages.publish.evidence.status` is `verified`, review its target and expiry before approving the current publish digest with `delivery approve --stage publish`. `unknown` means the verifier or a prerequisite could not establish the required evidence.
3. Run `delivery execute --stage publish` to submit. The engine asks the independent verifier again immediately before the write. A change to the verified evidence invalidates the previous approval. Expiry is enforced independently of the 24-hour approval lifetime.

The production profile may set `publishVerifier` to an independent, administrator-owned executable outside the repository. Its path and executable contents are included in the release profile fingerprint. Configure it before creating the plan. Its observation and confirmation sources must be controlled independently of project code, the signing build and the store submission path. It should verify device results and current store materials using its own authorized data sources. The checked-in adapters supply offline ledger identity and submission checks. Live device and materials observation requires an installed verifier. A configuration without it can proceed through beta and reports publish evidence as unknown. Beta receipts recorded by older engines lack a verification time boundary and cannot authorize a new publish through this gate.

## Adapter and verifier contract

The distributor command `publish-target REQUEST.json` reads the original beta ledger. It returns a `target` with `bundleId`, `destination`, `artifactSha256`, `certificateSha256` and `betaReceiptSha256`. Apple also returns `version`, `build`, `buildId` and `groupId`. Google Play also returns integer `versionCode`, `track` and `installedCertificateSha256`. Set `installedCertificateSha256` in the Google Play adapter policy to the Play App Signing certificate actually distributed to devices. The upload certificate remains `certificateSha256`. Install the updated Apple worker and update its pinned digest when upgrading the Apple adapter.

The independent executable is called as `verify-publish REQUEST.json`. Its input contains `requestId`, `target` and `binding` with the release plan identity, repository commit and tree, candidate verification evidence digest, signed artifact and certificate digests, and beta receipt digest and completion time. Return JSON with the same `requestId`, `outcome: "verified"` and a `proof` with the following fields, or return `outcome: "unknown"` if an item cannot be established.

| Field | Required value |
| --- | --- |
| `version` | Integer `1` |
| `bindingSha256` | SHA-256 of the request's `binding`, encoded using sorted object keys and compact JSON separators |
| `target` | The independently observed candidate target, matching the ledger target |
| `install` | Observation with `outcome: "passed"`, `layer: "physical"`, `source: "testflight"` or `"google-play"`, identical observed `target`, integer Unix `observedAt`, `reportSha256`, `checks` with `startup`, `criticalPath`, `permissionDenied` and `recovery` all true, and `cleanInstall: true` |
| `upgrade` | Same observation fields with a distinct report digest, `previous` containing the lower Apple `version` and `build` or Android `versionCode`, and `progressPreserved: true` in place of `cleanInstall` |
| `materials` | Integer Unix `observedAt`, `responsibleConfirmationSha256` matching the reviewed set, `items` with one content digest each for `screenshots`, `metadata`, `reviewNotes`, `privacyStatement` and `permissionDisclosure`, and for Apple the observed App Store `storeVersionId` |
| `expiresAt` | Integer Unix expiration, at most seven days after the oldest observation |

Keep the proof content stable across verification calls while those observations and materials remain current. Echo the new request ID at each call and check freshness and current facts each time. An observation predating the recorded beta completion cannot qualify. The verifier controls confidentiality and retention of the source reports and the responsible owner's confirmation. The engine keeps the bounded structured proof and references, without retaining the original reports or release materials.
