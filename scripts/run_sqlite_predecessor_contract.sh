#!/usr/bin/env bash
# Disposable Linux CI/QA VM only. Never run on an owner's workstation.
set -euo pipefail
umask 077

# The composite calls the same env-clearing launcher with planted variables
# before the proof. Never print a variable's value, even on failure.
for name in $(compgen -e); do
    case "$name" in
        GH_TOKEN|GITHUB_TOKEN|AVIBE_SQLITE_RELEASES_TOKEN|ACTIONS_*|OIDC*|*OIDC_TOKEN*)
            echo 'Credential variable reached the SQLite proof launcher' >&2; exit 1 ;;
    esac
done
if [[ ${1:-} == --check-env && $# == 1 ]]; then
    echo 'Planted GitHub, Actions runtime and OIDC variables were absent after launch'
    echo 'SQLite release metadata handoff supported'
    exit 0
fi
# Private mount/PID namespace setup, invoked with an empty environment.
if [[ ${1:-} == --namespace ]]; then
    shift
    [[ $EUID == 0 && $# -ge 9 ]]
    root=$1 volume=$2 source=$3 python=$4 prefix=$5 uv=$6 uid=$7 gid=$8 snapshot=$9
    shift 9
    umask 022
    mount -t tmpfs -o mode=0755,size=4m,nosuid,nodev tmpfs "$root"
    mkdir -p "$root"/{etc,proc,dev,src,proof}
    rb() {
        local src=$1 dst=$root$2
        if [[ -d $src ]]; then mkdir -p "$dst"; else mkdir -p "${dst%/*}"; touch "$dst"; fi
        mount --bind "$src" "$dst"
        mount -o remount,bind,ro,nosuid,nodev "$dst"
    }
    rb /usr /usr
    for name in bin sbin lib lib64; do
        [[ ! -e /$name ]] || ln -s "/usr/$name" "$root/$name"
    done
    for name in passwd group nsswitch.conf hosts resolv.conf localtime ssl ld.so.cache; do
        [[ ! -e /etc/$name ]] || rb "/etc/$name" "/etc/$name"
    done
    case "$prefix" in /usr|/usr/*) ;; *) rb "$prefix" "$prefix" ;; esac
    case "$uv" in /usr/*|"$prefix"/*) ;; *) rb "$uv" "$uv" ;; esac
    rb "$source" /src
    if [[ -n $snapshot ]]; then rb "$snapshot" /release-metadata.json; fi
    # Minimal character devices only; never pass host block devices or sockets.
    for dev in null zero random urandom; do
        touch "$root/dev/$dev"
        mount --bind "/dev/$dev" "$root/dev/$dev"
        mount -o remount,bind,ro,nosuid "$root/dev/$dev"
    done
    mount -t proc -o ro,nodev,nosuid,noexec proc "$root/proc"
    ln -s /proof/tmp "$root/tmp"
    mount --bind "$volume" "$root/proof"
    mount -o remount,bind,rw,nodev,nosuid "$root/proof"
    if [[ ${!#} == compact-fallback ]]; then
        # Isolated loopback-only network namespace: prevents localhost port
        # collisions with concurrent exercise and blocks external egress.
        ip link set lo up
        # Reuse the installed wheels read-only. The new home, WAL, temp files
        # and caches are on ordinary scratch, not either measured loop image.
        rb "${volume%/*}/final/work" /proof/work
    fi
    mount -o remount,ro "$root"
    exec chroot "$root" /usr/bin/setpriv --reuid "$uid" --regid "$gid" --clear-groups \
        --inh-caps=-all --ambient-caps=-all --bounding-set=-all --no-new-privs \
        /usr/bin/env -i "PATH=${uv%/*}:${python%/*}:/usr/bin:/bin" HOME=/proof/home TMPDIR=/proof/tmp \
        UV_CACHE_DIR=/proof/cache UV_NO_PYTHON_DOWNLOADS=1 PYTHONNOUSERSITE=1 \
        AVIBE_SQLITE_PROOF_VOLUME=/proof "AVIBE_BUILD_TAG=${1}" \
        "SETUPTOOLS_SCM_PRETEND_VERSION=${2}" /bin/bash -c \
        'cd /src; exec "$@"' bash "$python" -IB /src/scripts/sqlite_predecessor_contract.py "${@:3}" </dev/null
fi

[[ $(uname -s) == Linux && $EUID != 0 ]] || { echo 'SQLite proof needs a disposable, unprivileged Linux VM' >&2; exit 1; }
: "${AVIBE_DISPOSABLE_SQLITE_RUNNER:?explicit disposable runner approval required}"
[[ $AVIBE_DISPOSABLE_SQLITE_RUNNER == 1 && $# -ge 2 && $1 == --repo ]]
source=$(pwd -P)
metadata=${AVIBE_SQLITE_RELEASE_METADATA:-}
python=$(command -v python)
prefix=$($python -ISB -c 'import sys; print(sys.base_prefix)')
uv=$(realpath "$(command -v uv)")
# Clear both sides of sudo: PAM/sudoers can supply a new environment even
# when sudo itself was started without the caller's variables.
priv() {
    local system_path=/usr/sbin:/usr/bin:/sbin:/bin
    /usr/bin/env -i PATH="$system_path" /usr/bin/sudo -n -- \
        /usr/bin/env -i PATH="$system_path" "$@"
}
uid=$(id -u) gid=$(id -g)
activate=0 observe_no_shm=0
args=()
for arg; do
    case "$arg" in
        --activate) activate=1 ;;
        --observe-no-shm) observe_no_shm=1 ;;
        *) args+=("$arg") ;;
    esac
done
if (( observe_no_shm )); then
    [[ $activate == 0 && -n ${RUNNER_TEMP:-} ]]
fi
if (( activate )); then
    # Parse before provisioning; no untagged or malformed activation path.
    release_tag=
    for ((i=0; i<${#args[@]}; i++)); do
        if [[ ${args[i]} == --release-tag ]]; then release_tag=${args[i+1]:-}; fi
    done
    [[ -n $release_tag && $release_tag == "${AVIBE_BUILD_TAG:-}" ]]
fi
if [[ -n ${RUNNER_TEMP:-} ]]; then rm -f -- "$RUNNER_TEMP/sqlite-compact-result.json"; fi
scratch=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/sqlite-proof.XXXXXXXX")
bootstrap=$scratch/bootstrap final=$scratch/final jail=$scratch/jail jail_compact=$scratch/jail-compact
mkdir "$bootstrap" "$final" "$jail" "$jail_compact"
compact_pid=
cleanup() {
    if [[ -n ${compact_pid:-} ]]; then
        wait "$compact_pid" 2>/dev/null || true
    fi
    for dir in "$final" "$bootstrap"; do
        if mountpoint -q "$dir"; then priv umount "$dir" || return 1; fi
    done
    rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

make_volume() {
    local dir=$1 mib=$2
    local available
    available=$(df -Pm "$scratch" | awk 'NR==2 {print $4}')
    [[ $mib =~ ^[0-9]+$ && $mib -ge 384 && $mib -le 4096 && $available -ge $((mib + 2048)) ]] || {
        echo 'Not enough isolated runner capacity for bounded loop image' >&2; return 1;
    }
    fallocate -l "${mib}M" "$dir.img"
    [[ $(stat -c %b "$dir.img") -ge $((mib * 2048)) ]]
    env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin mkfs.ext4 -q -F -m 0 -E lazy_itable_init=0,lazy_journal_init=0 "$dir.img"
    priv mount -t ext4 -o loop,nodev,nosuid "$dir.img" "$dir"
    priv chown "$uid:$gid" "$dir"
    mkdir "$dir"/{home,tmp,cache}
    printf '{"capacity_volume_image_bytes":%s,"stage":"%s"}\n' "$((mib * 1048576))" "${dir##*/}"
}

run_phase() {
    local stage=$1; shift
    local dir=$1; shift
    local phase_jail=$jail snapshot=
    local unshare_extra=() metadata_args=()
    if [[ -n $metadata && ( $stage == seed || $stage == exercise ) ]]; then
        snapshot=$metadata/initial.json
        metadata_args=(--release-metadata /release-metadata.json)
    fi
    if [[ $stage == compact-fallback ]]; then
        phase_jail=$jail_compact
        unshare_extra=(--net)
    fi
    priv unshare --mount --propagation private --pid "${unshare_extra[@]+"${unshare_extra[@]}"}" --fork --kill-child -- /bin/bash "$source/scripts/run_sqlite_predecessor_contract.sh" \
        --namespace "$phase_jail" "$dir" "$source" "$python" "$prefix" "$uv" "$uid" "$gid" "$snapshot" \
        "${AVIBE_BUILD_TAG:-}" "${SETUPTOOLS_SCM_PRETEND_VERSION:-}" "${args[@]}" --capacity-phase "$stage" \
        ${metadata_args[@]+"${metadata_args[@]}"} "$@"
}

# Seed via the released wheel, then transplant before the final baseline.
make_volume "$bootstrap" 3072
run_phase seed "$bootstrap"
# Copy only the quiescent synthetic fixture/installed wheels. Keeping /proof
# constant preserves the released config and venv paths; no data is moved once
# the measured final-volume baseline has been taken.
size=$($python -ISB - "$bootstrap" <<'PY'
import json, math, pathlib, sys
p = pathlib.Path(sys.argv[1]) / 'work'
r = json.loads((p / 'bootstrap.json').read_text())
# Deduplicate hardlinked inodes across venvs because `cp -a` preserves hardlinks
# within the copied tree; avoids inflating the bounded final image size.
seen = set()
used = 0
for f in p.rglob('*'):
    if f.is_symlink():
        continue
    st = f.lstat()
    key = (st.st_dev, st.st_ino)
    if key not in seen:
        seen.add(key)
        used += st.st_blocks * 512
main = r['allocated_main']
if type(main) is not int or not 0 < main <= used or type(r['seed']['floor']) is not int:
    raise SystemExit('Invalid seeded capacity measurement')
other = used - main
print(math.ceil((main + other + r['seed']['floor']) / 1048576) + 512)
PY
)
make_volume "$final" "$size"
cp -a --reflink=never --sparse=never -- "$bootstrap/work" "$final/work"
if (( observe_no_shm )); then
    # Only stdout crosses this boundary; no writable mount or GitHub runtime
    # variables are added to the disposable bootstrap jail.
    if ! run_phase diagnostic "$bootstrap" | tee "$RUNNER_TEMP/sqlite-proof-no-shm.json"; then
        echo 'Informational no-SHM diagnostic did not complete; not refusal evidence' >&2
    fi
fi
priv umount "$bootstrap"
rm -- "$bootstrap.img"
rmdir "$bootstrap"
# Run compact-fallback concurrently with exercise: compact-fallback mounts
# $final/work read-only (only reading immutable bootstrap.json and installed
# venvs) in its own mount/PID/loopback-only net namespace, writing only to
# $scratch/compact outside the measured loop image.
compact=$scratch/compact
mkdir -p "$compact"/{work,home,tmp,cache}
compact_log=$scratch/compact-fallback.log
run_phase compact-fallback "$compact" >"$compact_log" 2>&1 &
compact_pid=$!
exercise_rc=0
run_phase exercise "$final" --proof-result /proof/verified.json || exercise_rc=$?
compact_rc=0
wait "$compact_pid" || compact_rc=$?
compact_pid=
if [[ -f $compact_log ]]; then cat "$compact_log"; fi
if (( exercise_rc != 0 )); then exit "$exercise_rc"; fi
if (( compact_rc != 0 )); then exit "$compact_rc"; fi
# A result is emitted only after the installed-wheel assertions pass in every mode.
# Missing evidence (including a skipped phase) cannot reach activation.
release_tag=
for ((i=0; i<${#args[@]}; i++)); do
    if [[ ${args[i]} == --release-tag ]]; then release_tag=${args[i+1]:-}; fi
done
"$python" -SB -m scripts.sqlite_compact_roundtrip "$compact/compact-result.json" "$(git rev-parse HEAD)" "$release_tag"
if [[ -n ${RUNNER_TEMP:-} ]]; then cp -- "$compact/compact-result.json" "$RUNNER_TEMP/sqlite-compact-result.json"; fi
if (( activate )); then
    if [[ -n $metadata ]]; then
        # The trusted caller will re-fetch and compare metadata before stamping.
        [[ -f $final/verified.json && ! -L $final/verified.json ]]
        cp -- "$final/verified.json" "$metadata/verified.json"
        exit 0
    fi
    # Only the parent applies the verified predecessor literal. All fixture and
    # proof processes ran with only /proof writable; no checkout write from jail.
    env -i PATH=/usr/bin:/bin "$python" -B - "$final/verified.json" <<'PY'
import json, pathlib, sys
from scripts.sqlite_predecessor_contract import BuildCapabilities, activate_build
facts = BuildCapabilities(**json.loads(pathlib.Path(sys.argv[1]).read_text()))
if (type(facts.predecessor_epoch) is not int or facts.predecessor_epoch < 4
        or type(facts.pre_cut_no_copy_epoch) is not int or facts.pre_cut_no_copy_epoch != 3):
    raise SystemExit('Incomplete constrained SQLite release evidence; nothing activated')
activate_build(facts)
print(json.dumps({'activated': True, 'verified_capabilities': facts._asdict()}))
PY
fi
