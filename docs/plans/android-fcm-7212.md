# Android background notifications (#7212)

The Android app currently posts unread-count alerts only while its process lives. Use the existing native relay and Web Push subscription protocol, with the Android amendments in [#7212](https://github.com/avibe-bot/avibe/issues/7212#issuecomment-8297925960). No instance, backend, iOS, production credentials or signing changes. The relay routes encrypted data only; the phone decrypts it, owns display and opens an authorized conversation.

- [x] Verify the existing instance ciphertext fixture on Android, including Unicode, corruption and wrong-key rejection. Keep receiver private keys and installation authorization out of Web content.
- [x] Gate Firebase on an explicit Android notification setting action, not an inherited default, OS permission or automatic Web reconciliation. No Analytics. Verify the merged manifest and dependency graph. Preserve local notifications without Play services, configuration or relay availability.
- [x] Bind through the account's profile transport. Serialize generation changes, preserve retryable cleanup, fence stale responses and callbacks, revoke and delete on disable, logout and account replacement. [Whole-installation revoke](https://github.com/avibe-bot/avibe/issues/7212#issuecomment-8298185465) deletes the token and fences late writes. A later activation binds at a higher generation.
- [x] Reuse native Web Push reconciliation, including late compatibility injection, with explicit enable and Android device copy. A confirmed registration for this account and instance owns display. Deduplicate by message ID, replace quiet updates only while present, validate taps against the current account and route.
- [ ] Run Android JVM and focused UI tests, production UI build and an API 35 Google Play emulator exercise using a local fake relay and synthetic data, without a Firebase project. Separately exercise the no-Google fallback. Distinguish test injection from real cloud delivery. Request independent review and follow the PR delivery gates.

## Validation boundaries

The API 35 AOSP exercise verifies the local-only fallback and the synthetic
provider path, including compatibility mode, no pre-consent traffic, rejecting
notification payloads before automatic display, duplicate suppression, quiet
updates, revocation and cold-start taps. The Google Play image and partner's
physical FCM device remain separate checks. Firebase Messaging 24.1.2 keeps the
existing native library inventory; the current 26.x line adds a DataStore JNI
library. The release packaging gate is unchanged.
