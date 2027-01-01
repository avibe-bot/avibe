"""One reviewed master manifest authorizes one exact engine index payload."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import model_hub_engine_rehearsal as rehearsal  # noqa: E402
from scripts.release_asset_download import download_to_path  # noqa: E402

producer, q = rehearsal.producer, rehearsal.q
channel = q.channel
MANIFEST = 'patches/model-hub-engine-channel.json'
ROOTS = 'vibe/model_hub_runtime/engine_channel_roots.json'
# What a publication rests on. While its signature is waited for, anything else may be merged.
RESTS_ON = (MANIFEST, ROOTS, '.github/workflows/model-hub-engine-manifest.yml',
            'scripts/model_hub_engine_manifest_publish.py', 'scripts/model_hub_engine_channel.py')
# The first Avibe that can read an engine built from our fork. It never leaves: whoever took an engine from a list has to
# read of its withdrawal in every later one.
OLDEST_READER = '3.2.12'
# The first Avibe that fetches a new engine without holding up its chats. Older ones would for minutes, again and again on a
# line that never brings it down whole (2027-01-01), so nothing new is offered to them.
FETCHES_BESIDE = '3.3.1'
Error = producer.ProducerError


def git(repo, *args):
    return subprocess.check_output(['git', '-C', repo, *args])


def manifest(repo, rev):
    entry = git(repo, 'ls-tree', rev, '--', MANIFEST).split()
    if not entry:
        return None, {}, {}
    if entry[:2] != [b'100644', b'blob']:
        raise Error('channel manifest must be a regular file')
    doc = channel.strict_json(git(repo, 'show', f'{rev}:{MANIFEST}'))
    unlisted = doc.pop('unlisted', {})
    if set(doc) != {'payload', 'rehearsals'} or not isinstance(doc['rehearsals'], dict) or not isinstance(unlisted, dict):
        raise Error('expected payload and rehearsal selectors')
    try:
        unlisted = {tag: channel.ReleaseIdentity(**identity) for tag, identity in unlisted.items()}
    except TypeError:
        raise Error('an unlisted engine keeps its min_avibe_version and manifest_sha256 on record') from None
    # This serialization is the signing contract. Never read a clock in the signer.
    payload = channel.parse_payload(json.dumps(doc['payload'], sort_keys=True, separators=(',', ':')).encode('ascii'))
    fallback_tags = {w.rollback_to for w in payload.revoked}
    for w in payload.revoked:
        if payload.release(w.asset_release_tag) and w.asset_release_tag not in fallback_tags:
            raise Error('withdrawn release metadata may remain only for a historical fallback')
    return payload, doc['rehearsals'], unlisted


def assert_current(repo, head):
    """Master still says what this publication was prepared from."""
    here = f'/repos/{producer.REPOSITORY}'
    master = rehearsal.api(f'{here}/git/ref/heads/master')['object']['sha']
    if master == head:
        return
    for path in RESTS_ON:
        if rehearsal.api(f'{here}/contents/{path}?ref={master}')['sha'] != git(repo, 'rev-parse', f'{head}:{path}').decode().strip():
            raise Error(f'master has another {path}; retry current master')


def successor(previous, desired, *, unlisted={}, recorded={}, origin=False):
    """``unlisted`` records engines that are offered no longer without being withdrawn: who has one keeps it, nobody else
    fetches it. Clients remember what they have read and refuse a list whole in which a known engine has another minimum
    or other bytes, then or when it returns. So its identity stays on record; ``recorded`` is what the list before had."""
    if previous and previous.raw == desired.raw:
        return
    if previous and desired.sequence <= previous.sequence:
        raise Error('changed bytes require a higher sequence')
    known = {**recorded, **producer._identities(previous)} if previous else {}
    if previous:
        channel.check_successor(known, previous.revoked, desired)
        for tag, identity in known.items():
            if not desired.release(tag) and not desired.tombstone(tag) and unlisted.get(tag) != identity:
                raise Error('removing a release requires an explicit withdrawal, or its identity in "unlisted"')
    for w in desired.revoked:
        if previous and previous.tombstone(w.asset_release_tag) == w:
            continue
        if desired.tombstone(w.rollback_to):
            # Only master knows which withdrawals are new; origin can lag by several merges.
            if not origin:
                raise Error('new withdrawal cannot name a withdrawn fallback')
            continue
        target = known.get(w.asset_release_tag)
        # A lagging origin may never have seen the retired master entry. The
        # merge preflight already checked that withdrawal against the actual
        # base manifest (or the floor for an unlisted packaged engine).
        if origin and target is None:
            continue
        minimum = channel.stable_version(target.min_avibe_version) if target else channel.FIRST_CHANNEL_AVIBE_VERSION
        if desired.release(w.rollback_to).minimum > minimum:
            raise Error('rollback target needs a newer Avibe than an affected client')


def verify_assets(payload):
    for release in payload.releases:
        if payload.tombstone(release.asset_release_tag):
            continue  # retained identity, not an installable archive
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work) / release.asset_release_tag
            directory.mkdir()
            (directory / q.MANIFEST_FILE).write_bytes(release.manifest_bytes)
            (directory / q.CANDIDATE_FILE).write_text(json.dumps({'schema_version': 1, 'asset_release_tag': release.asset_release_tag,
                'manifest_sha256': release.manifest_sha256, 'min_avibe_version': release.min_avibe_version}))
            q.require_published(directory, Path(work) / 'available')


def published_wheel(version, work):
    released = q.resolve_released_avibe(version, rehearsal.api)
    wheel = Path(work) / released.wheel_name
    download_to_path(released.wheel_url, wheel, max_bytes=released.wheel_size)
    if wheel.stat().st_size != released.wheel_size or q._sha256(wheel) != released.wheel_sha256:
        raise Error(f'{released.wheel_name} is not the published wheel')
    return wheel


def shipped_engine(version):
    """The engine a published stable Avibe installs itself, read from its immutable wheel as data."""
    with tempfile.TemporaryDirectory() as work:
        return q.bundled_engine_manifest(published_wheel(version, work))


def read_by_the_oldest(payload):
    """Let the oldest Avibe this list serves read all of it with its own code. It refuses a list with one entry that it
    cannot read, and then learns of no withdrawal either."""
    read = ('import sys; sys.path.insert(0, sys.argv[1]); from core import model_hub_engine_channel as reader; '
            'assert reader.__file__.startswith(sys.argv[1]); print(reader.parse_payload(sys.stdin.buffer.read()).sequence)')
    with tempfile.TemporaryDirectory() as work:
        wheel = published_wheel(OLDEST_READER, work)
        done = subprocess.run([sys.executable, '-I', '-c', read, str(wheel)], input=payload.raw, cwd=work, env={'PATH': os.defpath},
                              capture_output=True, timeout=60)
    if done.returncode or done.stdout.strip() != str(payload.sequence).encode():
        said = done.stderr.decode(errors='replace').strip().splitlines()[-1:] or ['nothing']
        raise Error(f'Avibe {OLDEST_READER} cannot read this list: {said[0][:300]}')


def verify_way_back(repo, base, desired, release, version):
    """An older engine that stands in the list only so that a newer one can be withdrawn.

    It lacks what the newest Avibe's own tests ask for, so no rehearsal of it can succeed. Instead these exact bytes were
    shipped by a stable Avibe, and their record, reviewed on master, names a minimum that is not lower here.
    """
    tag = release.asset_release_tag
    newer = any(other.revision > release.revision and other.minimum <= release.minimum and not desired.tombstone(other.asset_release_tag)
                for other in desired.releases)
    if not newer and tag not in {w.rollback_to for w in desired.revoked}:
        raise Error('without a rehearsal a release may only be the way back from a newer one')
    with tempfile.TemporaryDirectory() as work:
        record = Path(work) / tag
        record.mkdir()
        for file in (q.CANDIDATE_FILE, q.MANIFEST_FILE):
            (record / file).write_bytes(git(repo, 'show', f'{base}:patches/model-hub-engine-candidates/{tag}/{file}'))
        candidate = q.load_candidate(record)
    if candidate.manifest_bytes != release.manifest_bytes or channel.stable_version(candidate.min_avibe_version) > release.minimum:
        raise Error('the way back is not the engine and minimum of its reviewed record')
    if shipped_engine(version) != release.manifest_bytes:
        raise Error(f'Avibe {version} does not ship this engine')


def preflight(repo, base, head, *, harness):
    previous, _, recorded = manifest(repo, base)
    desired, receipts, unlisted = manifest(repo, head)
    if desired is None:
        if previous:
            raise Error('withdraw explicitly; the channel manifest cannot be deleted')
        return
    if previous and previous.raw == desired.raw:
        if unlisted != recorded:
            raise Error('"unlisted" changes only together with the list')
        return
    successor(previous, desired, unlisted=unlisted, recorded=recorded)
    for release in desired.releases:
        tag = release.asset_release_tag
        if previous and previous.release(tag) == release:
            continue
        if desired.tombstone(tag):
            raise Error('historical fallback metadata must retain its previously merged identity')
        if tag in receipts and set(receipts[tag]) == {'shipped_in'}:
            verify_way_back(repo, base, desired, release, receipts[tag]['shipped_in'])
            continue
        if release.minimum < channel.stable_version(FETCHES_BESIDE):
            raise Error(f'an engine is offered only to Avibe {FETCHES_BESIDE} and later: older ones hold up their chats while they fetch it')
        if tag not in receipts or set(receipts[tag]) != {'run', 'attempt'}:
            raise Error('promotion needs a designated rehearsal run and attempt')
        candidate = rehearsal.verify(harness, tag=tag, previous=previous, **receipts[tag])
        if (candidate.manifest_bytes, candidate.min_avibe_version) != (release.manifest_bytes, release.min_avibe_version):
            raise Error('rehearsal does not qualify these bytes and minimum')
    read_by_the_oldest(desired)
    verify_assets(desired)


def write_index(desired, envelope, *, bucket, roots, verifier, public, assert_current, unlisted={}):
    if producer.authenticate(envelope, roots=roots, verifier=verifier).raw != desired.raw:
        raise Error('signed artifact does not match the master manifest')
    stored = bucket.read()
    previous = producer.authenticate(stored[0], roots=roots, verifier=verifier) if stored else None
    successor(previous, desired, unlisted=unlisted, origin=True)
    if previous is None or previous.raw != desired.raw:
        verify_assets(desired)
        assert_current()
        bucket.replace(envelope, etag=stored[1] if stored else None)
    else:
        envelope = stored[0]
    # Right after the write the public address can still give out what stood there before.
    for wait in (5, 10, 20, 30, 30, None):
        with contextlib.suppress(Error):  # It is written. A net that fails now only hides it.
            if (bucket.read() or (None,))[0] == envelope and public() == envelope:
                return
        if wait:
            time.sleep(wait)
    raise Error('origin/public readback pending; retry the current manifest')


@contextlib.contextmanager
def disposable_avault(avault, bundle):
    """Import a wrapped signing key into a throwaway avault home; yields the verified avault and a caller of it."""
    from core.avault_verification import (
        AvaultVerificationError,
        build_avault_subprocess_env,
        prepare_verified_avault_launch,
    )

    try:
        launch = prepare_verified_avault_launch(candidate_path=avault)
    except AvaultVerificationError as exc:
        raise Error(f"channel avault binary could not be verified: {exc}") from exc
    with tempfile.TemporaryDirectory() as home:
        env = build_avault_subprocess_env(
            base_env={'HOME': home, 'AVAULT_HOME': home, 'AVAULT_STORE': 'file', 'PATH': os.defpath},
            deliver_run=False,
        )
        def call(args, data):
            process = subprocess.run(
                [launch.exec_path, *args],
                input=data,
                capture_output=True,
                cwd=launch.exec_dir,
                env=env,
                timeout=30,
            )
            if process.returncode:
                raise Error('channel avault operation failed')
            return process.stdout
        call(['key', 'import'], json.dumps(bundle['import']).encode())
        yield launch.exec_path, call


def sign_index(desired, roots, avault, bundle):
    with disposable_avault(avault, bundle) as (verified, call):
        return producer.sign_payload(desired.raw, key_id=roots.roots[0].key_id, key_name='MODEL_HUB_ENGINE_CHANNEL',
            key_envelope=bundle['envelope'], roots=roots, verifier=producer.avault_verifier(verified),
            sign=lambda data: json.loads(call(['sign'], data))['signature'])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('role', choices=['preflight', 'prepare', 'sign', 'upload'])
    p.add_argument('--repo', type=Path, default=Path.cwd())
    p.add_argument('--harness', type=Path, help='repository containing the reviewed producer revision')
    p.add_argument('--base')
    p.add_argument('--avault')
    p.add_argument('--envelope', type=Path)
    args = p.parse_args()
    head = git(args.repo, 'rev-parse', 'HEAD').decode().strip()
    if args.role == 'preflight':
        preflight(args.repo, args.base or head + '^1', head, harness=args.harness or args.repo)
        return
    if os.environ.get('GITHUB_REF') != 'refs/heads/master' or os.environ.get('GITHUB_REPOSITORY') != producer.REPOSITORY:
        raise Error('publication requires the master workflow')
    roots = channel.parse_trust_roots((args.repo / ROOTS).read_bytes())
    desired, _, unlisted = manifest(args.repo, head)
    if not roots.commissioned or not desired:
        if args.role == 'prepare':
            return
        raise Error('no commissioned manifest')
    assert_current(args.repo, head)
    if len(roots.roots) != 1 or desired.sequence < roots.sequence_floor:
        raise Error('manifest outside commissioned root policy')
    if args.role == 'prepare':
        read_by_the_oldest(desired)
        verify_assets(desired)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print(f'revision={head}', file=output)
        return
    verifier = producer.avault_verifier(args.avault)
    if args.role == 'sign':
        args.envelope.write_bytes(sign_index(desired, roots, args.avault, json.loads(os.environ.pop('CHANNEL_SIGNER_BUNDLE'))))
        return
    account = os.environ['R2_ACCOUNT_ID']
    if not re.fullmatch('[0-9a-f]{32}', account):
        raise Error('invalid mirror endpoint')
    bucket = producer.IndexBucket('avibe', f'https://{account}.r2.cloudflarestorage.com', producer._run_command)
    write_index(desired, args.envelope.read_bytes(), bucket=bucket, roots=roots, verifier=verifier,
                public=producer.fetch_public_index, assert_current=lambda: assert_current(args.repo, head), unlisted=unlisted)


if __name__ == '__main__':
    try:
        main()
    except (Error, q.QualificationError, channel.ChannelError) as exc:
        sys.exit(str(exc))
