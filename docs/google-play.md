# Google Play distributor

The optional distributor supports an existing Android phone app, signed App Bundles, an internal testing group configured in Play Console, and full production updates. The checked-in executable is disabled until the release administrator installs and configures it. Use an Android `production` profile with `artifactKind` set to `aab`, a separate administrator verifier, and the local approval flow in [release delivery](delivery.md).

## Configure the release host

1. Use a dedicated release account and one release host per app. Install `tools/delivery-adapters/google_play.py` as an executable under a root-owned directory outside the repository, such as `/private/etc/apploop/adapters/my-app/play`. Set its shebang to the absolute Python in a dedicated administrator-controlled virtual environment and keep the `-I` flag. Provision pinned, reviewed versions of `google-auth[requests]` and its dependencies in that environment. Use a compatible Python maintained by the release host. The executable, interpreter, dependency environment, policy, and canonical path ancestors must be protected from modification by the release account. [Google Auth transport documentation](https://google-auth.readthedocs.io/en/latest/reference/google.auth.transport.requests.html)
2. Enable the Google Play Developer API and grant a dedicated Google service account access to this single app in Play Console. Give it the app-level permissions needed to read and release to the internal and production tracks. Store its JSON key in an administrator-owned canonical path with no access for other users, such as mode `0640` with a dedicated release-account group. Avoid default application credentials and keep the JSON outside the repository and AppLoop state. [Google Play API setup](https://developers.google.com/android-publisher/getting_started)
3. Save the policy below as `adapter.json` alongside the executable and put its exact SHA-256 in the installed executable's `POLICY_SHA256` constant. Obtain the hash with `/usr/bin/shasum -a 256 /absolute/path/to/adapter.json`. Match the bundle ID, destination, and certificate fingerprint in the Android AppLoop profile. The certificate is the AAB upload-signing certificate verified by AppLoop. Google Play validates the uploaded bundle against the configured package and upload key. The release artifact AppLoop approves is the AAB, while Google Play generates and signs the APKs it distributes. [Play App Signing](https://developer.android.com/studio/publish/app-signing#app-signing-google-play)
4. Create an owner-only local directory at the policy's ledger path. Run the installed executable once as the release account with `init-ledger`. Keep its original database and lock file across releases, outages, and upgrades. Migrate only with the previous host offline and the original state intact. Configure the executable as the profile's `distributor`. Leave enough profile time for the upload plus multiple Google Play calls.
5. Prepare the Play Console app, internal tester membership, production eligibility, store listing, and compliance settings before starting the chain. Use an existing internal testing track that can accept an update without sending it for review. Use standard publishing for production. Before approving a track commit, check Publishing overview and resolve any other pending changes or release reviews. Keep other automation and Play Console edits for this package paused throughout the chain. Google Play can invalidate open edits and its publishing queue is app-wide. [Google Play edits](https://developers.google.com/android-publisher/edits) · [Internal testing](https://support.google.com/googleplay/android-developer/answer/9845334) · [Publishing overview](https://support.google.com/googleplay/android-developer/answer/9859654)

```json
{
  "kind": "google-play",
  "bundleId": "com.example.myapp",
  "destination": "example-android-google-play",
  "certificateSha256": "REPLACE_WITH_THE_LOWERCASE_PROFILE_CERTIFICATE_SHA256",
  "serviceAccount": "release@example-project.iam.gserviceaccount.com",
  "credentials": "/private/etc/apploop/credentials/example-play.json",
  "ledger": "/Users/release/apploop-play-ledger/my-app",
  "internalTrack": "internal",
  "apiTimeout": 600
}
```

Use the internal testing track identifier returned by Play for the configured app. The adapter accepts only `internal` and its documented `qa` identifier. It never falls back to a different track. A Play app with form-factor tracks, multiple releases on a target track, staged or halted releases on a target track, or bespoke release metadata needs a separate workflow. This adapter replaces an empty target track or its single completed, older, single-version release. Changing the pinned policy requires a new AppLoop plan. Complete a started chain under the same policy. [Google Play track identifiers](https://developers.google.com/android-publisher/tracks) · [Track release resource](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.tracks)

## Approve and reconcile

| Stage | Google Play operation | Receipt evidence |
| --- | --- | --- |
| `upload` | Uploads to a private edit without updating any track or committing the edit. | Play lists the exact bundle SHA-256 and its version code in that edit. |
| `beta` | Reuses the upload edit, targets internal testing, and commits without requesting review. | A new edit reports the matching SHA-256 and version code on the exact completed internal release. |
| `publish` | Rechecks the internal release, updates production in a fresh edit, and requests review on commit. | A separate observation edit reports the matching SHA-256 and version code on the exact completed production release. |

Each stage requires its own local full-digest approval. The publish approval authorizes submitting the release for review and public rollout after Google approves it. The two commit calls require Play to reject the edit if there are already changes in review. Each downstream stage checks the predecessor operation key and receipt digest from the ledger and uses the same AAB bytes, package, and destination. [Bundle SHA-256](https://developers.google.com/android-publisher/api-ref/rest/v3/edits.bundles) · [Edit commit parameters](https://developers.google.com/android-publisher/api-ref/rest/v3/edits/commit)

A receipt is an observation of Google Play's edit or track API. Independent review, managed publishing, device eligibility, propagation, and whether a tester or customer can install the new version from the store are outside that API observation. Check Publishing overview and the relevant tester or customer account for availability. The adapter reports pending while Play omits the exact release or bundle, including when it is only visible in the edit being committed.

Approve and run beta before the upload edit expires. A console change or another edit can invalidate the upload. The ledger reserves each operation before any release write, and later attempts only observe the reserved operation. After a transport failure or pending response, re-run the same AppLoop stage to reconcile. Re-enter the stage digest if its approval expired. An expired edit, an unresolved write, or a contradictory response may stay pending indefinitely and blocks a new chain for that package. Investigate in Play Console and retain the original ledger and AppLoop state. The adapter provides no automatic reset or replacement for unresolved operations.

Run the offline suite with `python3 -m unittest discover -s tests -p 'test_google_play.py' -v`. Its fake Play service exercises stage isolation, reconciliation, and byte and destination binding. Live upload, internal testing, and production publishing require a configured release host and have not been exercised by this suite.
