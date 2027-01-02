#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 3 ]]; then
  echo "usage: $0 <iroh-ffi-checkout> <upstream-aar> <output-directory>" >&2
  exit 2
fi

SOURCE_DIR=$1
UPSTREAM_AAR=$2
OUTPUT_DIR=$3
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck disable=SC1091
source "$SCRIPT_DIR/versions.env"

[[ -d "$SOURCE_DIR" ]] || { echo "iroh-ffi checkout does not exist: $SOURCE_DIR" >&2; exit 1; }
[[ -f "$UPSTREAM_AAR" ]] || { echo "upstream AAR does not exist: $UPSTREAM_AAR" >&2; exit 1; }
mkdir -p "$OUTPUT_DIR"

SOURCE_DIR=$(cd "$SOURCE_DIR" && pwd)
UPSTREAM_AAR="$(cd "$(dirname "$UPSTREAM_AAR")" && pwd)/$(basename "$UPSTREAM_AAR")"
OUTPUT_DIR=$(cd "$OUTPUT_DIR" && pwd)

ACTUAL_COMMIT=$(git -C "$SOURCE_DIR" rev-parse HEAD)
[[ "$ACTUAL_COMMIT" = "$IROH_FFI_COMMIT" ]] || {
  echo "iroh-ffi checkout commit is $ACTUAL_COMMIT, expected $IROH_FFI_COMMIT" >&2
  exit 1
}

echo "$UPSTREAM_AAR_SHA256  $UPSTREAM_AAR" | sha256sum --check --strict

if ! git -C "$SOURCE_DIR" apply --check "$SCRIPT_DIR/iroh-ffi-no-portmapper.patch"; then
  echo "the pinned iroh-ffi checkout no longer matches the feature patch" >&2
  exit 1
fi
git -C "$SOURCE_DIR" apply "$SCRIPT_DIR/iroh-ffi-no-portmapper.patch"

EXPECTED_DEP='iroh = { version = "1.0.0", default-features = false, features = ["metrics", "tls-ring"] }'
grep -Fqx "$EXPECTED_DEP" <(grep '^iroh = ' "$SOURCE_DIR/Cargo.toml") || {
  echo "patched iroh dependency is not the expected no-portmapper form" >&2
  exit 1
}

export CARGO_TARGET_DIR="$OUTPUT_DIR/cargo-target"
TARGET_DIR="$CARGO_TARGET_DIR"

assert_16kb_cargo_config() {
  local config_file="$SOURCE_DIR/.cargo/config.toml"
  [[ -f "$config_file" ]] || { echo "missing upstream .cargo/config.toml: $config_file" >&2; exit 1; }
  python3 - "$config_file" <<'PY'
from pathlib import Path
import sys
try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

config = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
targets = config.get("target") or {}
required = (
    "aarch64-linux-android",
    "armv7-linux-androideabi",
    "i686-linux-android",
    "x86_64-linux-android",
)
for target in required:
    flags = (targets.get(target) or {}).get("rustflags") or []
    if "link-arg=-Wl,-z,max-page-size=16384" not in flags:
        raise SystemExit(f"missing 16 KB page-size linker flag for {target} in .cargo/config.toml")
PY
}

prepare_vendored_dependencies() {
  local vendor_dir="$OUTPUT_DIR/vendor"
  local config_file="$SOURCE_DIR/.cargo/config.toml"
  local vendor_config="$OUTPUT_DIR/vendor-config.toml"
  local irpc_iroh_manifest

  assert_16kb_cargo_config
  rm -rf "$vendor_dir"
  echo '==> vendor locked dependencies for the transitive irpc-iroh feature patch'
  cargo +"$RUST_VERSION" vendor --locked --versioned-dirs "$vendor_dir" > "$vendor_config"
  # Append rather than overwrite so upstream Android 16 KB rustflags remain intact.
  printf '\n' >> "$config_file"
  cat "$vendor_config" >> "$config_file"
  assert_16kb_cargo_config

  irpc_iroh_manifest=$(find "$vendor_dir" -path '*/irpc-iroh-*/Cargo.toml' -print -quit)
  [[ -n "$irpc_iroh_manifest" ]] || {
    echo "could not find vendored irpc-iroh Cargo.toml" >&2
    exit 1
  }
  python3 - "$irpc_iroh_manifest" <<'PY'
from hashlib import sha256
from pathlib import Path
import json
import sys

manifest = Path(sys.argv[1])
text = manifest.read_text(encoding="utf-8")
old = '[dependencies.iroh]\nversion = "1"\n'
new = '[dependencies.iroh]\nversion = "1"\ndefault-features = false\n'
if text.count(old) != 1:
    raise SystemExit(f"expected one irpc-iroh iroh dependency block, found {text.count(old)}")
manifest.write_text(text.replace(old, new), encoding="utf-8")

checksum_path = manifest.parent / '.cargo-checksum.json'
checksum = json.loads(checksum_path.read_text(encoding="utf-8"))
checksum.setdefault('files', {})['Cargo.toml'] = sha256(manifest.read_bytes()).hexdigest()
checksum_path.write_text(json.dumps(checksum, sort_keys=True, separators=(',', ':')) + '\n', encoding="utf-8")
PY
  grep -A2 '^\[dependencies\.iroh\]' "$irpc_iroh_manifest" | grep -Fqx 'default-features = false' || {
    echo "irpc-iroh still enables iroh default features" >&2
    exit 1
  }
}

cd "$SOURCE_DIR"
prepare_vendored_dependencies

assert_feature_graph() {
  local target=$1
  local graph_file="$OUTPUT_DIR/feature-graph-${target}.txt"
  echo "==> cargo feature graph for $target"
  cargo +"$RUST_VERSION" tree --locked --target "$target" --edges features -p iroh-ffi \
    | tee "$graph_file"

  if grep -En 'iroh feature "fast-apple-datapath"|noq feature "fast-apple-datapath"|noq-udp feature "fast-apple-datapath"|iroh feature "portmapper"' "$graph_file"; then
    echo "forbidden iroh/noq feature reached the $target graph" >&2
    exit 1
  fi
  local_discovery_pattern='(^|[^[:alnum:]])(address[-_ ]?lookup|dns[-_ ]?sd|dnssd|local[-_ ]?net(work)?|mdns|m[-_ ]?dns|multicast|service[-_ ]?discovery|zeroconf)([^[:alnum:]]|$)'
  if grep -Ein "$local_discovery_pattern" "$graph_file"; then
    echo "forbidden multicast/mDNS/local-network discovery reached the $target graph" >&2
    exit 1
  fi
  grep -Fq 'iroh feature "metrics"' "$graph_file" || {
    echo "iroh metrics feature is missing from the $target graph" >&2
    exit 1
  }
  grep -Fq 'iroh feature "tls-ring"' "$graph_file" || {
    echo "iroh tls-ring feature is missing from the $target graph" >&2
    exit 1
  }
}

ANDROID_TARGETS=(
  aarch64-linux-android
  armv7-linux-androideabi
  i686-linux-android
  x86_64-linux-android
)

for target in "${ANDROID_TARGETS[@]}"; do
  assert_feature_graph "$target"
done

RESOLVED_IROH_FEATURES_JSON=$(python3 - "$OUTPUT_DIR"/feature-graph-*.txt <<'PY'
import json
import re
import sys
from pathlib import Path

features = set()
for name in sys.argv[1:]:
    for line in Path(name).read_text(encoding="utf-8").splitlines():
        match = re.search(r'(?:^|\s)iroh feature "([^"]+)"', line)
        if match:
            features.add(match.group(1))
if not features:
    raise SystemExit("could not extract resolved iroh features from feature graphs")
print(json.dumps(sorted(features)))
PY
)
echo "resolved iroh features: $RESOLVED_IROH_FEATURES_JSON"

NDK_ROOT="${ANDROID_NDK_HOME:-${ANDROID_HOME:-}/ndk/$ANDROID_NDK_VERSION}"
[[ -d "$NDK_ROOT" && -f "$NDK_ROOT/source.properties" ]] || {
  echo "pinned Android NDK $ANDROID_NDK_VERSION not found at: $NDK_ROOT" >&2
  exit 1
}
grep -Fqx "Pkg.Revision = $ANDROID_NDK_VERSION" "$NDK_ROOT/source.properties" || {
  echo "Android NDK at $NDK_ROOT does not match pinned version $ANDROID_NDK_VERSION" >&2
  cat "$NDK_ROOT/source.properties" >&2
  exit 1
}

TOOLCHAIN_BIN="$NDK_ROOT/toolchains/llvm/prebuilt/linux-x86_64/bin"
[[ -d "$TOOLCHAIN_BIN" ]] || { echo "NDK LLVM toolchain bin not found: $TOOLCHAIN_BIN" >&2; exit 1; }

build_android_abi() {
  local abi=$1
  local target=$2
  local clang_prefix=$3
  local upper_target
  local lower_target
  upper_target=$(echo "$target" | tr '[:lower:]-' '[:upper:]_')
  lower_target=$(echo "$target" | tr '-' '_')

  local cc="$TOOLCHAIN_BIN/${clang_prefix}${ANDROID_MIN_SDK}-clang"
  local cxx="$TOOLCHAIN_BIN/${clang_prefix}${ANDROID_MIN_SDK}-clang++"
  local ar="$TOOLCHAIN_BIN/llvm-ar"
  local ranlib="$TOOLCHAIN_BIN/llvm-ranlib"
  [[ -x "$cc" && -x "$cxx" && -x "$ar" && -x "$ranlib" ]] || {
    echo "missing NDK toolchain tools for $abi ($cc)" >&2
    exit 1
  }

  echo "==> build $abi ($target) at Android API $ANDROID_MIN_SDK"
  env \
    "CARGO_TARGET_${upper_target}_LINKER=$cc" \
    "CARGO_TARGET_${upper_target}_AR=$ar" \
    "CC_${lower_target}=$cc" \
    "CXX_${lower_target}=$cxx" \
    "AR_${lower_target}=$ar" \
    "RANLIB_${lower_target}=$ranlib" \
    cargo +"$RUST_VERSION" build --locked --release --lib -p iroh-ffi --target "$target"

  install -D -m644 \
    "$TARGET_DIR/$target/release/libiroh_ffi.so" \
    "$OUTPUT_DIR/jni/$abi/libiroh_ffi.so"
}

rm -rf "$OUTPUT_DIR/jni"
build_android_abi arm64-v8a aarch64-linux-android aarch64-linux-android
build_android_abi armeabi-v7a armv7-linux-androideabi armv7a-linux-androideabi
build_android_abi x86 i686-linux-android i686-linux-android
build_android_abi x86_64 x86_64-linux-android x86_64-linux-android

echo '==> verify ELF 16 KB LOAD alignment, API level and JNI export'
ELF_JSON="$OUTPUT_DIR/elf-check.json"
python3 "$SCRIPT_DIR/check_elf.py" \
  --jni-dir "$OUTPUT_DIR/jni" \
  --expected-api "$ANDROID_MIN_SDK" \
  > "$ELF_JSON"

{
  echo "=== check_elf.py summary ==="
  cat "$ELF_JSON"
  for abi in arm64-v8a armeabi-v7a x86 x86_64; do
    echo "=== llvm-readelf -lW jni/$abi/libiroh_ffi.so ==="
    "$TOOLCHAIN_BIN/llvm-readelf" -lW "$OUTPUT_DIR/jni/$abi/libiroh_ffi.so"
  done
} | tee "$OUTPUT_DIR/elf-check.log"

UPSTREAM_VERSION="${IROH_FFI_TAG#v}"
AAR_NAME="iroh-android-${UPSTREAM_VERSION}-${IROH_ANDROID_REVISION}.aar"
AAR_PATH="$OUTPUT_DIR/$AAR_NAME"

echo "==> assemble deterministic $AAR_NAME with published classes.jar and rebuilt libiroh_ffi.so"
python3 - "$UPSTREAM_AAR" "$OUTPUT_DIR/jni" "$AAR_PATH" "$ANDROID_MIN_SDK" "$UPSTREAM_CLASSES_JAR_SHA256" <<'PY'
import hashlib
from pathlib import Path
import sys
import zipfile

upstream_aar = Path(sys.argv[1])
jni_dir = Path(sys.argv[2])
output_aar = Path(sys.argv[3])
min_sdk = int(sys.argv[4])
expected_classes_sha = sys.argv[5]

abis = ("arm64-v8a", "armeabi-v7a", "x86", "x86_64")
expected_files = {
    "R.txt",
    "AndroidManifest.xml",
    "classes.jar",
    "META-INF/com/android/build/gradle/aar-metadata.properties",
    *(f"jni/{abi}/libiroh_ffi.so" for abi in abis),
}

with zipfile.ZipFile(upstream_aar) as src:
    if src.testzip() is not None:
        raise SystemExit("corrupt upstream AAR")
    names = [info.filename for info in src.infolist() if not info.is_dir()]
    if len(names) != len(set(names)) or set(names) != expected_files:
        raise SystemExit(
            f"unexpected upstream AAR entries: missing={sorted(expected_files - set(names))}, "
            f"unexpected={sorted(set(names) - expected_files)}"
        )
    classes_jar = src.read("classes.jar")
    actual_classes_sha = hashlib.sha256(classes_jar).hexdigest()
    if actual_classes_sha != expected_classes_sha:
        raise SystemExit(f"upstream classes.jar SHA-256 mismatch: {actual_classes_sha} != {expected_classes_sha}")
    manifest_text = src.read("AndroidManifest.xml").decode("utf-8")
    old_sdk = 'android:minSdkVersion="24"'
    new_sdk = f'android:minSdkVersion="{min_sdk}"'
    if manifest_text.count(old_sdk) != 1:
        raise SystemExit(f"expected one {old_sdk} in upstream AndroidManifest.xml")
    manifest_bytes = manifest_text.replace(old_sdk, new_sdk).encode("utf-8")
    entries = {
        "AndroidManifest.xml": manifest_bytes,
        "META-INF/com/android/build/gradle/aar-metadata.properties": src.read(
            "META-INF/com/android/build/gradle/aar-metadata.properties"
        ),
        "R.txt": src.read("R.txt"),
        "classes.jar": classes_jar,
    }

for abi in abis:
    entries[f"jni/{abi}/libiroh_ffi.so"] = (jni_dir / abi / "libiroh_ffi.so").read_bytes()

with zipfile.ZipFile(output_aar, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as dst:
    for name in sorted(entries):
        info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        dst.writestr(info, entries[name])
PY

python3 "$SCRIPT_DIR/check_elf.py" \
  --aar "$AAR_PATH" \
  --expected-api "$ANDROID_MIN_SDK" \
  --classes-jar-sha256 "$UPSTREAM_CLASSES_JAR_SHA256" \
  > "$OUTPUT_DIR/aar-check.json"

(cd "$OUTPUT_DIR" && sha256sum "$AAR_NAME") | tee "$OUTPUT_DIR/${AAR_NAME}.sha256"

RUSTC_VERSION=$(rustc +"$RUST_VERSION" --version)
python3 - "$OUTPUT_DIR" "$SCRIPT_DIR/versions.env" "$RUSTC_VERSION" "$RESOLVED_IROH_FEATURES_JSON" "$AAR_NAME" <<'PY'
import hashlib
import json
from pathlib import Path
import shlex
import sys

out = Path(sys.argv[1])
pins = {}
for line in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines():
    if line and not line.startswith("#"):
        key, val = line.split("=", 1)
        pins[key] = shlex.split(val)[0]

rustc = sys.argv[3]
resolved_features = json.loads(sys.argv[4])
aar_name = sys.argv[5]
aar_path = out / aar_name
aar_check = json.loads((out / "aar-check.json").read_text(encoding="utf-8"))

manifest = {
    "iroh_ffi_tag": pins["IROH_FFI_TAG"],
    "iroh_ffi_commit": pins["IROH_FFI_COMMIT"],
    "iroh_core_version": pins["IROH_CORE_VERSION"],
    "iroh_relay_version": pins["IROH_RELAY_VERSION"],
    "noq_version": pins["NOQ_VERSION"],
    "features": ["metrics", "tls-ring"],
    "resolved_iroh_features": resolved_features,
    "excluded_iroh_features": ["fast-apple-datapath", "portmapper"],
    "excluded_local_discovery": ["multicast", "mDNS", "local-network address lookup"],
    "rust_toolchain": pins["RUST_VERSION"],
    "rustc": rustc,
    "android_ndk_version": pins["ANDROID_NDK_VERSION"],
    "android_min_sdk": int(pins["ANDROID_MIN_SDK"]),
    "abis": ["arm64-v8a", "armeabi-v7a", "x86", "x86_64"],
    "aar_name": aar_name,
    "aar_sha256": hashlib.sha256(aar_path.read_bytes()).hexdigest(),
    "upstream_aar_sha256": pins["UPSTREAM_AAR_SHA256"],
    "classes_jar_sha256": aar_check["classes_jar_sha256"],
    "libraries": aar_check["libraries"],
}
(out / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
PY

echo "built Android iroh artifacts in $OUTPUT_DIR"
