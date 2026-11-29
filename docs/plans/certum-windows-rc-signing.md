# Certum-signed Windows desktop releases

## Contract

Canonical Windows desktop tags (`gh-vX.Y.ZrcN` and stable `vX.Y.Z`) are
Authenticode-signed with the pinned `ssign` 0.1.9 Windows binary and Certum
SimplySign. Each Authenticode signature is checked by `scripts/verify-certum.ps1`
for publisher, code-signing EKU, RFC 3161 timestamp, and tamper rejection. The
Avibe updater's Minisign signature is separate: it is produced afterwards, in
the `desktop-updater` environment, over the final Authenticode-signed
installer, and is not counted among the Authenticode signatures below.

The policy follows the tag (`requires_inner_signing` in
`scripts/desktop_release.py`):

| Windows releases | Authenticode-signed files | `.SIGNATURE` | `.SOURCE.json` |
| --- | --- | --- | --- |
| Published before Certum signing (#3273) | none | `installer-unsigned` | schema 1–3 |
| Certum outer-only, up to and including every `gh-v3.2.10rcN` and `v3.2.10` | NSIS installer | `installer-certum-authenticode-timestamped` | schema 3–4 |
| From `gh-v3.2.11rc1` and `v3.2.11` | `avibe-desktop.exe`, `computer-use\cua-driver.exe`, NSIS installer | the outer token, then `shell-certum-authenticode-timestamped` and `driver-certum-authenticode-timestamped` | schema 5 |

On the new line each Windows tag therefore carries exactly three Authenticode
signatures: two inner, one outer. The NSIS-generated `uninstall.exe` and plugin
DLLs are not Avibe payloads and are not claimed as signed. The executables in
`runtime.zip` (CPython, venv and pip/distlib launchers, pywin32 tools, Node)
keep the exact bytes upstream shipped, whether or not upstream signed them. A
PE missing from the classified vendor list fails the build; nothing is signed
by pattern. Manual (`workflow_dispatch`) Windows builds stay unsigned
(`installer-unsigned`). No published asset is retrofitted.

## Job graph on the new line (`desktop-release.yml`)

1. `desktop-packages` (Windows, no Certum secrets) compiles once with
   `tauri build --no-bundle` and uploads two artifacts: `windows-inner-input`
   (the shell and patched driver, hashed) and `windows-bundle-input` (release
   config, `runtime.zip`, runtime manifest, driver provenance). The signers never
   receive the vendor Runtime.
2. `sign-inner` (`windows-signing`) accepts exactly those two regular PE files
   at the hashes from step 1, bound to the source SHA and target, rejecting
   missing, extra, duplicate, or already signed inputs. One `ssign` batch signs
   both; each is verified before either is released.
3. `bundle-windows` (no signing credentials) checks the signed hashes, puts the
   files into their slots, runs `npm ci --ignore-scripts` and
   `tauri bundle --bundles nsis --no-sign --no-binary-patching`, then
   `scripts/windows_bundle_receipt.py` reads the actual installer's file table
   without running it: both installed PEs must match the signed hashes, the
   runtime manifest must bind the installed `runtime.zip`, and every vendor PE
   hash must equal its input.
4. `sign-outer` (`windows-signing`) signs only the installer whose hash
   step 3 read back, and verifies it.
5. `finalize-inner-windows` (`desktop-updater`) records `.SOURCE.json`,
   `.SIGNATURE`, and `.SHA256SUMS` from the final signed installer and the
   installed-payload receipt, then produces the Minisign update manifest when
   the updater channel is enabled. `stage-desktop` publishes.

On the outer-only line, `desktop-packages` builds the NSIS installer in one
step and `certum-windows-sign` signs it and records the metadata, as before.
The dispatch workflow enforces the cutoff using its own commit: a new-line tag
whose source lacks inner signing cannot enter the old path. New-line transfers
use producer artifact IDs. The finalizer compares installer and receipt bytes
with the producer digests, including both hashes from `sign-inner`, before
signing the update.

Both signing jobs run no npm, build, NSIS, or handed-off binary, and share
verification code but no token cache. `windows-signing` secrets are mapped to
`CERTUM_EMAIL` and `CERTUM_OTP` for one child invocation; signer output is
captured in memory; the bearer-token disk cache is blocked by pointing
`XDG_RUNTIME_DIR` at a regular file. No credential directory is uploaded or
cached, and a failed or uncertain signing step is never retried automatically.
Any failure stops the Windows release.

## Release metadata

Schema 5 keeps `prepared_binary_sha256` as the unsigned build output, records
`packaged_sha256` from the signed driver read back from the installer (it must
differ from the prepared hash), and adds `installed_sha256` for both signed PEs.
The signer's payload-preservation check links the before and after bytes.

For a tag on the new line the verifier accepts only schema 5, so a record with
the inner evidence stripped cannot pass as an older policy. Older tags keep
their existing rules: schema 1–2 with `installer-unsigned`, schema 3–4 with the
outer Certum token. Installed clients are unaffected: the native
updater trusts only the Minisign-signed update manifest and the installer's
length, SHA-256, and Minisign signature, never `.SIGNATURE`, `.SHA256SUMS`, or
Authenticode. The update manifest format and key are unchanged. The release
CLI shipped in 3.2.7 and 3.2.8 compares `.SIGNATURE` exactly and cannot
re-verify schema-5 records; that is a tooling limit, not an update break.

## Owner approval

The owner approved migrating stable `v*` releases to Certum Authenticode
signing on 2026-11-10 at 01:53 (UTC+08:00).

## Acceptance

Every release: download the public Windows installer from the GitHub release
and check Authenticode validity, publisher, timestamp, final public hash, the
updater manifest, and tamper rejection. On the new line, also check each
installed signed PE the same way and compare it with `installed_sha256`.

Before the first schema-5 stable release, the new line passes a published
two-RC production update on a disposable ordinary-user Windows x64 install, with
Defender and SmartScreen on:

1. Install published RC A, enable pre-release updates, record a session and
   settings sentinel, and start the app.
2. Let the installed app discover published RC B (inner-signed) through its
   production channel and embedded key, and choose **Download and Install**;
   B's installer is not launched by hand.
3. Record both tags' asset hashes, manifest and signature verification, the
   old PID and new process and version, the unchanged install path, and the
   preserved sentinel. Check Runtime health and exercise the driver (for
   example `tools/list`).
4. Compare both installed signed PE hashes with B's `installed_sha256` and save
   the publisher, timestamp, and Defender results.

Prefer both RCs on the new policy, and also cover an outer-only 3.2.10 client
updating to B. Hosted fixture acceptance
(`desktop-native-update-acceptance.yml`) uses fixture releases and a fixture
key; it does not count. If the walk fails, stable stays on the last known-good
release and the fix ships in a new RC; existing assets are never replaced.

## Risks and residuals

- Signing does not guarantee that SmartScreen or Defender stay quiet: inner
  signatures give new file hashes that start without reputation. Record
  prompts separately from detections; report a false positive through
  Microsoft file submission, never by an exclusion. A hosted Windows Server
  image is not evidence of consumer reputation.
- Certum's published allowance for this certificate is 5,000 cloud signatures
  per month with no documented short-window rate; three per tag is negligible.
  Stop on throttling rather than retrying.
- Each tag adds two signer calls (about 15 seconds) and an estimated 3–6
  standard runner minutes for the extra jobs; measure the first two tags.
- Vendor executables in `runtime.zip` remain as signed or unsigned as upstream
  shipped them.
- Unchanged by this work: the verifier expects the outer Certum token on every
  Windows tag record of schema 3 or later, so a schema-3 record published with
  `installer-unsigned` before #3273 does not re-verify.
