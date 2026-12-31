# Remote Access system credentials

avault keeps the tunnel token, the instance secret and the session secret. `config.json` holds references only.

## The form

- The envelopes are in `state/vault/system/remote.vibe_cloud/`, sealed under **a key file of their own**, `state/vault/remote-access/machine.key`, written by avault with owner-only access (mode 0600; an owner-only ACL on Windows). Avibe opens them with avault's one-shot command and `--store file`. They never ask the macOS Keychain or a TPM, so the login session does not matter. The resident agent and the User Vault keep the host's default store.
- What the key file protects: a `config.json` written after the move holds no key. A copy of the whole Avibe folder has the key as well, and goes on on another computer without binding again.
- avault refuses a key file that others could read, which a copied folder can look like. Avibe then makes that folder and file private to this user and tries once more; a link, or a file this user may not change, stays refused.
- The session credential is a document `{v, signing_key, filing_key, filing_key_verifies_until}`, or one secret for both uses. `signing_key` signs sign-ins, OAuth handshakes and private Show Page visits. `filing_key` is the name this pairing's devices, notifications, mail and Health data are filed under, and never changes with the signing key. Until `filing_key_verifies_until`, a sign-in signed with `filing_key` is still verified. Pairing, reset and rotation replace the document as a whole.
- `state/vault/remote-access/binding.json` is the last good `remote_access` section: addresses and references. It follows every save and is removed when the binding is.

## The move

- `REMOTE_ACCESS_SEALING_ENABLED` switches it: on for macOS and Linux, off for Windows until a damaged binding can be cleared there. Switched off, no credential moves and nothing is written beside `config.json`; a binding that a later release has moved is opened, saved and copied as below.
- After a start the service has confirmed, it seals all three credentials of a plaintext binding in one transaction, or none. It draws a new signing key; the old session secret stays as the filing key and verifies sign-ins for 30 more days, the time after which an unused sign-in ends anyway.
- A home that an earlier version may have used waits seven days from the first confirmed start of a version that moves (`state/remote-access-move.json`): a version older than this form starts on a moved binding and keeps it, but Remote Access stays closed there until Avibe is updated again. The service lock says whether the version that ran last knows the form; after one that does not, the seven days begin anew. A new home, also one that a command made before the first start, and a binding that has moved already do not wait. A binding made during the wait stays in plain text until it ends.
- Once a later start has opened the moved credentials, the three values are blanked in the copies of `config.json` that Avibe itself wrote (`config.json.bak-<label>-<time>`); the rest of a copy stays as it is. Copies that somebody else made are not touched, so an old one still holds working credentials. A settings file that names an Avibe without all three credentials, as such a copy does when somebody puts it back, takes that Avibe's binding from `binding.json`.
- It waits while a pairing, a reset or a restart is under way, and needs no login session. Without avault it stays as it is and is tried again.
- The release before this one reads the form, so going back one version keeps Remote Access, sign-ins and linked devices.

## Tunnel token renewal

`vibe.tunnel_renewal.ENABLED` is on by default. Only the UI service's connector monitor initiates renewal, on a requested, running connection after the controller has confirmed startup. It checks all three sealed credentials and verifies a round trip through the Remote Access key file. Windows does not participate. Set `AVIBE_REMOTE_RENEWAL=off` in the service environment to keep one computer out.

- The monitor connects before publishing an operation. A connection failure leaves no new journal. If the issuer does not know the route, a first 404 (including an HTML error page) removes the journal without changing the connector or settings. The monitor asks again after a day or on a fresh service start.
- `state/vault/remote-access/renewal.json` is owner-only. It names a pairing epoch, start time and step, with an avault envelope for the operation ID while open. Readers compare the epoch first. Pairing and reset retire the file. `vibe remote status --json` reports `renewal`: `none`, `open_before_token`, `asleep`, `open_after_token`, `renewed` or `refused`. Only a refusal has `renewal_reason` (`closed` or `renewed_elsewhere`).
- A 404 after an earlier request may have arrived keeps the ID, marks the step `asleep` and retries after ten minutes. Another answer clears the mark. There is no wait while asleep. Only in the first hour of awake time with an outstanding request before the token commit does startup give replay up to five seconds and a service-initiated update wait up to ten minutes.
- UI processes can overlap during restart. A nonblocking, process-wide file lock gives one monitor the attempt until it finishes, not during backoff. Before spawning, the owner rechecks the candidate slot and settings under the connector lifecycle lock. Another process cannot adopt an in-progress trial as an orphan.
- The monitor retries the same operation after an unanswered POST. It takes binding admission before dispatch and again for publication, never across issuer I/O. `renew` does not reserve the connector lane; ordinary recovery may start while the call is in flight. The trial and `done` reserve it across processes. Normal calls have 30 seconds and require at least ten seconds remaining to send. Late answers are discarded, but `done` holds the reservation until the worker exits or a further 20 seconds elapse.
- Before publication the monitor checks the request, epoch, credential generations and journal again. The token must name the same account and tunnel with a different 32-byte secret. Only a verified envelope is published. The journal names the intended generation before the settings rename; until that generation is in settings, the operation is still before the token.
- While the previous connector serves, a candidate must have four registered lines and an increase in **its own** request counter during at most 30 public health probes. A successful probe alone is not evidence. A timeout below four registrations counts as a missed proof window. After three misses, a serving connector stays until an ordinary start. If the previous connector is down, the first registered candidate line suffices without a probe. Promotion publishes the candidate's hash, then drains the old PID. Other candidate starts stand aside for at most one hour after the token commit. Stop, withdrawal and binding changes take precedence.
- `done` names the active connector from its loopback `/ready` once at least one line is registered. An unfinished answer is checked again after a minute. Completion removes the operation envelope. A version that reads sealed credentials but does not know the journal uses whichever generation settings name; it cannot replay an outstanding operation.

## Rules

- Never copy a resolved value to settings, diagnostics or a new identity format. A change in storage alone must not change a cookie, binding, journal, mail scope or push receipt.
- Unseal before writer locks, pin only matching immutable generations inside them, and defer while custody is unavailable.
- Only verified damage admits local repair. What this version cannot read pauses Remote Access and is tried again; it is never called damage.
- **A settings file that cannot be read does not take Remote Access with it.** Readers take the section from `binding.json`; nothing overwrites the damaged file, and saves stay refused until it is repaired.
- A restart first opens the credentials as the next start will, and is refused if it cannot.
- Keep `/ready` unchanged; report incidents through `/api/health`.

No change to the User Vault, the avault protocol or hosted custody.
