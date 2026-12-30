import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'

const expectedNoticeCodes = [
  'adopted',
  'database_disk_full',
  'database_disk_full_unconfirmed',
  'database_migrating',
  'database_migration_timeout',
  'device_recovery_busy',
  'device_recovery_failed',
  'external_service_unavailable',
  'insufficient_disk_space',
  'interrupted_first_start',
  'invalid_origin',
  'launcher_exited',
  'partial_cut_record_conflict',
  'partial_cut_waiting_for_process',
  'partial_cut_waiting_for_recovery',
  'preparing',
  'probing',
  'ready',
  'ready_timeout',
  'registry_busy',
  'registry_link_target_missing',
  'registry_phase_unknown',
  'registry_recovery_files_present',
  'registry_unreadable',
  'runtime_discovery_failed',
  'runtime_install_failed',
  'runtime_not_found',
  'runtime_ownership_lost',
  'runtime_spawn_failed',
  'runtime_stop_failed',
  'runtime_stopped',
  'starting',
  'takeover_recovering',
  'takeover_rolling_back',
  'takeover_starting',
  'takeover_stopping',
  'takeover_unrecovered_cli',
  'takeover_unrecovered_desktop',
  'takeover_unrecovered_reinstall',
  'takeover_updating_cli',
  'workbench_navigation_failed',
]

async function catalog(locale) {
  const source = await readFile(
    new URL(`../../ui/src/i18n/${locale}.json`, import.meta.url),
    'utf8',
  )
  return JSON.parse(source).desktopBootstrap
}

function leafShape(value, prefix = '') {
  return Object.entries(value)
    .flatMap(([key, child]) => {
      const path = prefix ? `${prefix}.${key}` : key
      return child && typeof child === 'object'
        ? leafShape(child, path)
        : [path]
    })
    .sort()
}

function placeholders(value) {
  return [...value.matchAll(/\{\{([a-zA-Z0-9_]+)\}\}/g)]
    .map((match) => match[1])
    .sort()
}

const [en, zh] = await Promise.all([catalog('en'), catalog('zh')])

assert.deepEqual(leafShape(zh), leafShape(en), 'desktop locale keys must match')
assert.deepEqual(
  Object.keys(en.notices).sort(),
  expectedNoticeCodes,
  'notice catalog must exactly match the frozen Rust contract',
)
assert.deepEqual(Object.keys(zh.notices).sort(), expectedNoticeCodes)

const notificationKeys = [
  'answer.alreadyChoice',
  'answer.alreadyText',
  'answer.answerAgain',
  'answer.gone',
  'answer.notDelivered',
  'answer.notSent',
  'answer.placeholder',
  'answer.reply',
  'answer.send',
  'answer.stale',
  'answer.unavailable',
  'answerRequested.body',
  'answerRequested.title',
  'approvalRequested.body',
  'approvalRequested.title',
  'remoteAccessPaused.body',
  'remoteAccessPaused.title',
  'runCanceled.body',
  'runCanceled.title',
  'runFailed.body',
  'runFailed.title',
  'runSucceeded.body',
  'runSucceeded.title',
  'toggle',
]
assert.deepEqual(leafShape(en.notifications), notificationKeys)
assert.deepEqual(leafShape(zh.notifications), notificationKeys)
for (const key of notificationKeys) {
  const english = key.split('.').reduce((value, segment) => value[segment], en.notifications)
  const chinese = key.split('.').reduce((value, segment) => value[segment], zh.notifications)
  assert.ok(english.length > 0 && chinese.length > 0)
  assert.deepEqual(placeholders(chinese), placeholders(english), `placeholder mismatch for notifications.${key}`)
}

for (const code of expectedNoticeCodes) {
  const enEntry = en.notices[code]
  const zhEntry = zh.notices[code]
  if (typeof enEntry === 'string' && typeof zhEntry === 'string') {
    assert.ok(enEntry.length > 0 && zhEntry.length > 0, `empty notice for ${code}`)
    assert.deepEqual(
      placeholders(zhEntry),
      placeholders(enEntry),
      `placeholder mismatch for ${code}`,
    )
  } else if (enEntry && typeof enEntry === 'object' && zhEntry && typeof zhEntry === 'object') {
    const parts = Object.keys(enEntry).sort()
    assert.deepEqual(Object.keys(zhEntry).sort(), parts, `notice entry keys mismatch for ${code}`)
    assert.ok(parts.includes('do') && parts.includes('why'), `notices.${code} must include do and why`)
    if (code === 'takeover_unrecovered_desktop' || code === 'takeover_unrecovered_reinstall') {
      assert.deepEqual(parts, ['do', 'doWindows', 'why'], `notices.${code} must include do, doWindows, and why`)
    }
    for (const part of parts) {
      assert.equal(typeof enEntry[part], 'string', `notices.${code}.${part} must be a string in en`)
      assert.equal(typeof zhEntry[part], 'string', `notices.${code}.${part} must be a string in zh`)
      assert.ok(enEntry[part].length > 0 && zhEntry[part].length > 0, `empty notices.${code}.${part}`)
      assert.deepEqual(
        placeholders(zhEntry[part]),
        placeholders(enEntry[part]),
        `placeholder mismatch for ${code}.${part}`,
      )
    }
  } else {
    assert.fail(`mismatched notice entry shape for ${code}`)
  }
}

for (const key of leafShape(en.updater)) {
  assert.ok(en.updater[key].length > 0 && zh.updater[key].length > 0)
  assert.deepEqual(placeholders(en.updater[key]), placeholders(zh.updater[key]), `updater.${key}`)
}
