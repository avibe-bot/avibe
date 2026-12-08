import assert from 'node:assert/strict';
import test from 'node:test';
import { liveUpdateTarget } from './target.mjs';

const stableTag = 'v3.2.12';
const stableUrl = 'https://github.com/avibe-bot/avibe/releases/download/v3.2.12/Avibe_3.2.12_x86_64-pc-windows-msvc.exe';
const rcTag = 'gh-v3.2.12rc9';
const rcUrl = 'https://github.com/avibe-bot/avibe/releases/download/gh-v3.2.12rc9/Avibe_3.2.12-rc.9_x86_64-pc-windows-msvc.exe';

test('stable stays on Stable and selects explicit check, never prerelease opt-in', () => {
  assert.deepEqual(liveUpdateTarget(stableTag, stableUrl), {
    mode: 'stable', check_action: 'stable_explicit_check', target: '3.2.12', runtime: '3.2.12', url: stableUrl,
  });
});

test('RC selects the existing prerelease opt-in and keeps distinct PE and Runtime versions', () => {
  assert.deepEqual(liveUpdateTarget(rcTag, rcUrl), {
    mode: 'rc', check_action: 'prerelease_opt_in', target: '3.2.12-rc.9', runtime: '3.2.12rc9', url: rcUrl,
  });
});

test('rejects noncanonical and malformed tags', () => {
  for (const tag of [undefined, '3.2.12', 'V3.2.12', 'v3.02.12', 'v3.2.012', 'v3.2.12-rc.9', 'v3.2.12+meta', 'v3.2.12\n', 'gh-v3.2.12', 'gh-v3.2.12rc0', 'gh-v3.2.12rc09', 'gh-v3.2.12rc9-extra', 'gh-v3.2.12rc9\n']) {
    assert.throws(() => liveUpdateTarget(tag, stableUrl), { message: 'invalid_target_tag' });
  }
  for (const tag of ['v3.2.11', 'v2.9.9999', 'gh-v3.2.11rc9']) {
    assert.throws(() => liveUpdateTarget(tag, stableUrl), { message: 'target_not_forward_from_3_2_11' });
  }
});

test('binds the installer URL to the literal host, repository, tag, and filename', () => {
  for (const [tag, url, other] of [[stableTag, stableUrl, rcUrl], [rcTag, rcUrl, stableUrl]]) {
    for (const invalid of [other, undefined, `${url}?x=1`, `${url}#x`, `${url}\n`, url.replace('/avibe-bot/avibe/', '/other/avibe/'), url.replace('github.com', 'github.com.example.org'), url.replace('github.com/', 'github.com:443/'), url.replace('https:', 'http:'), url.replace('.exe', '.exe.zip')]) {
      assert.throws(() => liveUpdateTarget(tag, invalid), { message: 'invalid_release_asset_input' });
    }
  }
});
