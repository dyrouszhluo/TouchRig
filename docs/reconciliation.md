# Reconcile a store operation after a timeout

Keep the original AppLoop state and distributor database. `delivery status` reports the recorded operation key and latest observation. A timeout can leave the store processing the request while AppLoop waits for a receipt.

```sh
apploop --project "$PROJECT" delivery reconcile --delivery-id "$DELIVERY_ID" --stage "$STAGE" --json
```

Reconciliation uses the original operation key for `upload`, `beta`, or `publish`. It can record a matching receipt and advance the stage even if the original approval expired. Running plain `delivery execute` again on an attempted stage also performs this read-only provider check.

| Observation | Next action |
| --- | --- |
| Confirmed receipt | The stage completes and returns its redacted receipt digest. |
| `pending` | Check again or investigate with the store operator. The stage stays blocked. |
| `absent` | Review the current stage digest and run `delivery execute --retry` with the same delivery ID and stage. |
| `provider-write-required` | Review the provider action below and run `delivery reconcile --allow-provider-write` with the same delivery ID and stage. |

An explicit retry requires a confirmed-absence observation and checks absence again before dispatch. Both explicit write paths require an unexpired local approval of the current stage digest. If `approvalCurrent` is false, use `delivery approve` in a local terminal with the current `reviewDigest`. The retry keeps the artifact, destination, and operation key intact. If the new observation finds a receipt, AppLoop records it directly. If the new observation is inconclusive, AppLoop leaves the stage pending.

## Provider limits

**App Store Connect.** The original ledger records a reservation before dispatch. An unreserved key can be offered for retry, and the retry checks the exact remote target before reserving and dispatching. After a reservation exists, a lost upload acknowledgment can leave the result indefinitely pending. A build with the same version and build number alone cannot establish which IPA bytes were uploaded. Investigate unresolved reservations with the authorized store operator.

**Google Play.** A read-only query can inspect an existing upload edit and check whether the original track edit still exists. Once the original track edit closes, verifying the committed bundle and track requires opening a new edit. A new edit can invalidate another active edit for the same service account. `--allow-provider-write` authorizes opening and deleting that observation edit after the adapter checks that the original edit is closed. It performs no upload, track update, or commit. A missing or expired edit alone leaves the operation unresolved. Keep other Play Console and API writers paused as required by the single-writer setup. [Google Play edit concurrency](https://developers.google.com/android-publisher/concurrency-considerations)

Preserve both journals through outages and adapter upgrades. AppLoop pins distributor bytes to its delivery plan. For an in-flight plan pinned to a legacy adapter without `observe`, have the authorized release operator investigate the original key and reservation. Deleting local state, reinitializing the adapter database, or modifying a reservation can defeat duplicate protection.

## Adapter contract

An installed distributor's `observe REQUEST.json` has no provider-side effects. It can return a matching `{"state":"succeeded","key":"…","receipt":"…"}`, `{"state":"pending","key":"…"}`, or `{"state":"absent","key":"…"}`. Return `absent` only with authoritative evidence the original operation has yet to dispatch. In the reference adapters this is the original, authoritative store adapter ledger, where reservation precedes dispatch. Transport errors, incomplete processing, expired edits, or a matching version without artifact attribution do not prove absence.

`retry REQUEST.json ARTIFACT` is an explicit write path. It must preserve the same operation identity, independently recheck reservation and provider preconditions, reserve durably before dispatch, and prevent another write when the key is already reserved. When a provider cannot observe without changing remote state, return `{"state":"pending","key":"…","reason":"provider-write-required"}`. The optional `reconcile REQUEST.json` command may then perform the specified observation side effect and return authoritative success or pending. It cannot dispatch the release. AppLoop requires a current stage approval before invoking it.
