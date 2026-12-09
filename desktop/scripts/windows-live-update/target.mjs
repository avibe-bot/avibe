const component = '(?:0|[1-9][0-9]{0,3})';
const stableTag = new RegExp(`^v(${component}\\.${component}\\.${component})$`);
const rcTag = new RegExp(`^gh-v(3\\.${component}\\.${component})rc([1-9][0-9]{0,3})$`);

export function liveUpdateTarget(tag, url) {
  const stable = stableTag.exec(tag);
  const rc = rcTag.exec(tag);
  const match = stable ?? rc;
  if (!match || match[0] !== tag) throw new Error('invalid_target_tag');
  const [, core, number] = match;
  const [major, minor, patch] = core.split('.').map(Number);
  if (major < 3 || (major === 3 && (minor < 2 || (minor === 2 && patch <= 11)))) {
    throw new Error('target_not_forward_from_3_2_11');
  }
  const target = rc ? `${core}-rc.${number}` : core;
  const runtime = rc ? `${core}rc${number}` : core;
  const canonicalUrl = `https://github.com/avibe-bot/avibe/releases/download/${tag}/Avibe_${target}_x86_64-pc-windows-msvc.exe`;
  if (url !== canonicalUrl) throw new Error('invalid_release_asset_input');
  return {
    mode: rc ? 'rc' : 'stable',
    check_action: rc ? 'prerelease_opt_in' : 'stable_explicit_check',
    target, runtime, url: canonicalUrl,
  };
}

if (import.meta.main) {
  try {
    console.log(JSON.stringify(liveUpdateTarget(process.env.LIVE_TARGET_TAG, process.env.LIVE_TARGET_URL)));
  } catch (error) {
    // Return only a fixed reason, never dispatch inputs.
    const reason = ['invalid_target_tag', 'target_not_forward_from_3_2_11', 'invalid_release_asset_input'].includes(error.message)
      ? error.message : 'target_validation_failed';
    console.log(JSON.stringify({ reason }));
    process.exitCode = 1;
  }
}
