const component = '(?:0|[1-9][0-9]{0,3})';
const stableTag = new RegExp(`^v(${component}\\.${component}\\.${component})$`);
const rcTag = new RegExp(`^gh-v(3\\.${component}\\.${component})rc([1-9][0-9]{0,3})$`);
const DEFAULT_PREVIOUS_TAG = 'v3.2.11';

function parseReleaseTag(tag, invalidReason) {
  const stable = stableTag.exec(tag);
  const rc = rcTag.exec(tag);
  const match = stable ?? rc;
  if (!match || match[0] !== tag) throw new Error(invalidReason);
  const [, core, number] = match;
  const [major, minor, patch] = core.split('.').map(Number);
  const rcNum = rc ? Number(number) : null;
  const target = rc ? `${core}-rc.${number}` : core;
  const runtime = rc ? `${core}rc${number}` : core;
  const url = `https://github.com/avibe-bot/avibe/releases/download/${tag}/Avibe_${target}_x86_64-pc-windows-msvc.exe`;
  return { tag, mode: rc ? 'rc' : 'stable', major, minor, patch, isStable: !rc, rcNum, target, runtime, url };
}

function compareRelease(a, b) {
  for (const field of ['major', 'minor', 'patch']) {
    if (a[field] !== b[field]) return a[field] - b[field];
  }
  if (a.isStable !== b.isStable) return a.isStable ? 1 : -1;
  return (a.rcNum ?? 0) - (b.rcNum ?? 0);
}

export function liveUpdateTarget(tag, url) {
  const parsed = parseReleaseTag(tag, 'invalid_target_tag');
  const floor = parseReleaseTag(DEFAULT_PREVIOUS_TAG, 'invalid_previous_tag');
  if (compareRelease(parsed, floor) <= 0) {
    throw new Error('target_not_forward_from_3_2_11');
  }
  if (url !== parsed.url) throw new Error('invalid_release_asset_input');
  return {
    mode: parsed.mode,
    check_action: parsed.mode === 'rc' ? 'prerelease_opt_in' : 'stable_explicit_check',
    target: parsed.target,
    runtime: parsed.runtime,
    url: parsed.url,
  };
}

export function liveUpdatePlan(targetTag, targetUrl, previousTag = DEFAULT_PREVIOUS_TAG, previousUrl = undefined) {
  const prevTag = previousTag || DEFAULT_PREVIOUS_TAG;
  const prev = parseReleaseTag(prevTag, 'invalid_previous_tag');
  const next = parseReleaseTag(targetTag, 'invalid_target_tag');
  if (compareRelease(next, prev) <= 0) {
    throw new Error(prevTag === DEFAULT_PREVIOUS_TAG ? 'target_not_forward_from_3_2_11' : 'target_not_forward_from_previous');
  }
  if (targetUrl !== next.url) throw new Error('invalid_release_asset_input');
  if (previousUrl !== undefined && previousUrl !== prev.url) throw new Error('invalid_release_asset_input');
  const checkAction = prev.mode === 'rc'
    ? 'rc_explicit_check'
    : (next.mode === 'rc' ? 'prerelease_opt_in' : 'stable_explicit_check');
  return {
    mode: next.mode,
    check_action: checkAction,
    target: next.target,
    runtime: next.runtime,
    url: next.url,
    previous_tag: prev.tag,
    previous_mode: prev.mode,
    previous_target: prev.target,
    previous_runtime: prev.runtime,
    previous_url: prev.url,
  };
}

export function parseLiveScenario(raw) {
  if (raw === undefined || raw === null || raw === '') return 'update';
  if (raw === 'update' || raw === 'rollback') return raw;
  throw new Error('invalid_live_scenario');
}

if (import.meta.main) {
  try {
    const previousTag = process.env.LIVE_PREVIOUS_TAG || DEFAULT_PREVIOUS_TAG;
    const previousUrl = process.env.LIVE_PREVIOUS_URL;
    const scenario = parseLiveScenario(process.env.LIVE_SCENARIO);
    console.log(JSON.stringify({
      ...liveUpdatePlan(process.env.LIVE_TARGET_TAG, process.env.LIVE_TARGET_URL, previousTag, previousUrl),
      scenario,
    }));
  } catch (error) {
    // Return only a fixed reason, never dispatch inputs.
    const allowed = [
      'invalid_previous_tag',
      'invalid_target_tag',
      'target_not_forward_from_3_2_11',
      'target_not_forward_from_previous',
      'invalid_release_asset_input',
      'invalid_live_scenario',
    ];
    const reason = allowed.includes(error.message) ? error.message : 'target_validation_failed';
    console.log(JSON.stringify({ reason }));
    process.exitCode = 1;
  }
}
