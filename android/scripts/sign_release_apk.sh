#!/usr/bin/env bash
set -euo pipefail

fail() { printf '::error::%s\n' "$1" >&2; exit 1; }
[[ $# == 3 ]] || fail 'Usage: sign_release_apk.sh BUILD_TOOLS UNSIGNED_APK SIGNED_APK'
for var in ANDROID_RELEASE_KEYSTORE_BASE64 ANDROID_RELEASE_STORE_PASSWORD ANDROID_RELEASE_KEY_ALIAS ANDROID_RELEASE_KEY_PASSWORD; do
  [[ -n ${!var:-} ]] || fail "Missing Android release environment secret: $var"
done

tools=$1
unsigned=$2
signed=$3
[[ -f "$unsigned" && ! -e "$signed" ]] || fail 'Expected an unsigned input APK and a new output path.'

verify_release_package() {
  local metadata
  if ! metadata=$("$tools/aapt" dump badging "$1"); then
    fail 'Cannot read Android release package metadata.'
  fi
  [[ "$metadata" == "package: name='bot.avibe.android' "* ]] || fail 'Unexpected Android release package ID.'
  ! grep -qx 'application-debuggable' <<< "$metadata" || fail 'The release APK is debuggable.'
}

verify_release_package "$unsigned"

umask 077
work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/android-signing.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
keystore="$work/release.keystore"
if ! printf '%s' "$ANDROID_RELEASE_KEYSTORE_BASE64" | LC_ALL=C tr -d '[:space:]' | base64 --decode > "$keystore" || [[ ! -s "$keystore" ]]; then
  fail 'The Android release keystore secret is not valid nonempty base64.'
fi
unset ANDROID_RELEASE_KEYSTORE_BASE64

"$tools/zipalign" -P 16 -f 4 "$unsigned" "$work/aligned.apk"
"$tools/apksigner" sign \
  --ks "$keystore" --ks-key-alias "$ANDROID_RELEASE_KEY_ALIAS" \
  --ks-pass env:ANDROID_RELEASE_STORE_PASSWORD --key-pass env:ANDROID_RELEASE_KEY_PASSWORD \
  --out "$work/signed.apk" "$work/aligned.apk"
unset ANDROID_RELEASE_STORE_PASSWORD ANDROID_RELEASE_KEY_ALIAS ANDROID_RELEASE_KEY_PASSWORD

report=$("$tools/apksigner" verify --verbose --print-certs "$work/signed.apk")
fingerprint=$(sed -n 's/^Signer #1 certificate SHA-256 digest: //p' <<< "$report")
[[ "$fingerprint" =~ ^[0-9a-f]{64}$ ]] || fail 'Could not read one Android release certificate fingerprint.'
grep -qx 'Number of signers: 1' <<< "$report" || fail 'The release APK must have exactly one signer.'
grep -Fqx 'Verified using v2 scheme (APK Signature Scheme v2): true' <<< "$report" || fail 'The release APK did not verify with APK Signature Scheme v2.'
if grep -Eiq '^Signer #[0-9]+ certificate DN:.*CN=Android Debug(,|$)' <<< "$report" || [[ "$fingerprint" == 9bbfdcf530c500d2c3043415c67b025371d8bb102f1cc1ae79fb355efe26cc6c ]]; then
  fail 'An Android debug certificate cannot sign this release.'
fi
"$tools/zipalign" -c -P 16 4 "$work/signed.apk"
verify_release_package "$work/signed.apk"

mkdir -p -- "$(dirname -- "$signed")"
mv -- "$work/signed.apk" "$signed"
printf 'Android release certificate SHA-256: %s\n' "$fingerprint"
if [[ -n ${GITHUB_STEP_SUMMARY:-} ]]; then
  printf 'Android release certificate SHA-256: `%s`\n' "$fingerprint" >> "$GITHUB_STEP_SUMMARY"
fi
