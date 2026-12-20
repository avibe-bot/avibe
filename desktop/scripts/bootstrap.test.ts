import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'

import { bootstrapCardMarkup } from '../../ui/src/desktop/bootstrapDom.ts'
import { projectBootstrapCard, type BootstrapCatalog } from '../../ui/src/desktop/bootstrapView.ts'

async function loadCatalog(locale: 'en' | 'zh'): Promise<BootstrapCatalog> {
  const source = await readFile(new URL(`../../ui/src/i18n/${locale}.json`, import.meta.url), 'utf8')
  return JSON.parse(source).desktopBootstrap as BootstrapCatalog
}

async function loadLockedCopy(): Promise<Map<string, string>> {
  const source = await readFile(new URL('../../tests/fixtures/desktop_i18n_locked_copy.json', import.meta.url), 'utf8')
  const manifest = JSON.parse(source) as { entries: Array<{ id: string; expected: string }> }
  return new Map(manifest.entries.map((entry) => [entry.id, entry.expected]))
}

test('desktop/index.html matches the shared shipped bootstrap markup and starts with origin hidden', async () => {
  const html = (await readFile(new URL('../index.html', import.meta.url), 'utf8')).replaceAll('\r\n', '\n')
  const expectedMain = bootstrapCardMarkup('/src-tauri/icons/128x128.png')
  assert.ok(
    html.includes(expectedMain),
    'desktop/index.html <main> must stay identical to bootstrapCardMarkup so design frames render the shipped DOM',
  )
  assert.match(html, /<p\b[^>]*\bid="origin-row"[^>]*\bhidden\b[^>]*>\s*<code\b[^>]*\bid="origin"[^>]*><\/code>\s*<\/p>/)
})

test('starting and ready statuses never expose the local address, while failures with an origin keep it', async () => {
  const zh = await loadCatalog('zh')
  const origin = 'http://127.0.0.1:5123'

  for (const phase of ['probing', 'starting', 'ready'] as const) {
    const view = projectBootstrapCard(
      { phase, origin, attempt: 1, notice: { code: phase }, retryable: false },
      zh,
    )
    assert.equal(view.origin, null, `${phase} must hide local address`)
  }

  const failed = projectBootstrapCard(
    { phase: 'failed', origin, attempt: 3, notice: { code: 'ready_timeout', seconds: 120 }, retryable: true },
    zh,
  )
  assert.equal(failed.origin, origin)
  assert.equal(failed.showTrack, false)
  assert.equal(failed.showRetry, true)
})

test('insufficient_disk_space projects rounded GB, nothing_changed clause, and mono path without altering older notices', async () => {
  const [en, zh, locked] = await Promise.all([loadCatalog('en'), loadCatalog('zh'), loadLockedCopy()])
  const origin = 'http://127.0.0.1:5123'
  const path = '/Volumes/Data/Avibe/state'

  const unchanged = projectBootstrapCard(
    {
      phase: 'failed',
      origin,
      attempt: 1,
      notice: { code: 'insufficient_disk_space', need_bytes: 2_100_000_001, path, nothing_changed: true },
      retryable: true,
    },
    en,
  )
  assert.equal(unchanged.message, locked.get('bootstrap.insufficient_disk_space.do.en'))
  assert.equal(unchanged.hint, locked.get('bootstrap.insufficient_disk_space.why.en'))
  assert.equal(unchanged.origin, path)

  const recovered = projectBootstrapCard(
    {
      phase: 'failed',
      origin,
      attempt: 1,
      notice: { code: 'insufficient_disk_space', need_bytes: 1, path, nothing_changed: false },
      retryable: true,
    },
    zh,
  )
  assert.equal(recovered.message, locked.get('bootstrap.insufficient_disk_space.do.zh'))
  assert.equal(recovered.hint, locked.get('bootstrap.insufficient_disk_space.whyUnconfirmed.zh'))
  assert.equal(recovered.origin, path)

  const legacy = projectBootstrapCard(
    { phase: 'failed', origin, attempt: 1, notice: { code: 'runtime_not_ready' }, retryable: true },
    en,
  )
  assert.equal(legacy.message, en.genericFailure)
  assert.equal(legacy.hint, null)
  assert.equal(legacy.origin, origin)
})

test('external_service_unavailable renders the CLI-installed message in zh and en with Retry kept', async () => {
  const [en, zh, locked] = await Promise.all([loadCatalog('en'), loadCatalog('zh'), loadLockedCopy()])
  const origin = 'http://127.0.0.1:5123'
  const status = {
    phase: 'failed' as const,
    origin,
    attempt: 3,
    notice: { code: 'external_service_unavailable' },
    retryable: true,
  }

  const zhView = projectBootstrapCard(status, zh)
  assert.equal(zhView.message, locked.get('bootstrap.external_service_unavailable.zh'))
  assert.equal(zhView.showRetry, true)
  assert.equal(zhView.origin, origin)
  assert.equal(zhView.documentTitle, zh.notRunningTitle)

  const enView = projectBootstrapCard(status, en)
  assert.equal(enView.message, locked.get('bootstrap.external_service_unavailable.en'))
  assert.equal(enView.showRetry, true)
  assert.equal(enView.origin, origin)
  assert.equal(enView.documentTitle, en.notRunningTitle)

  const waiting = projectBootstrapCard(
    { phase: 'probing', origin, attempt: 2, notice: { code: 'probing', external_reconnect: true }, retryable: false },
    zh,
    { slow: true },
  )
  assert.equal(waiting.showHint, false)
  assert.equal(waiting.hint, null)
})

test('takeover_cards render locked zh copy, immediate keepOpen hint, and unrecovered action/explanation', async () => {
  const [en, zh, locked] = await Promise.all([loadCatalog('en'), loadCatalog('zh'), loadLockedCopy()])

  const runningCodes = [
    'takeover_stopping',
    'takeover_starting',
    'takeover_updating_cli',
    'takeover_rolling_back',
    'takeover_recovering',
  ] as const

  for (const code of runningCodes) {
    const zhView = projectBootstrapCard(
      { phase: 'starting', origin: '', attempt: 0, notice: { code }, retryable: false },
      zh,
      { slow: false },
    )
    assert.equal(zhView.message, locked.get(`bootstrap.${code}.zh`))
    assert.equal(zhView.hint, locked.get('bootstrap.takeoverKeepOpen.zh'))
    assert.equal(zhView.showHint, true)
    assert.equal(zhView.showTrack, true)
    assert.equal(zhView.origin, null)
    assert.equal(zhView.showActions, false)
    assert.equal(zhView.documentTitle, 'Avibe')

    const enView = projectBootstrapCard(
      { phase: 'starting', origin: '', attempt: 0, notice: { code }, retryable: false },
      en,
      { slow: false },
    )
    assert.equal(enView.message, en.notices[code])
    assert.equal(enView.hint, en.takeoverKeepOpen)
    assert.equal(enView.showHint, true)
    assert.equal(enView.showTrack, true)
    assert.equal(enView.origin, null)
  }

  const zhUnrecovered = projectBootstrapCard(
    { phase: 'failed', origin: '', attempt: 0, notice: { code: 'takeover_unrecovered' }, retryable: true },
    zh,
  )
  assert.equal(zhUnrecovered.message, locked.get('bootstrap.takeover_unrecovered.do.zh'))
  assert.equal(zhUnrecovered.hint, locked.get('bootstrap.takeover_unrecovered.why.zh'))
  assert.equal(zhUnrecovered.messageParts.some((part) => part.kind === 'command' && part.text === 'vibe start'), true)
  assert.deepEqual(
    zhUnrecovered.hintParts,
    [
      { kind: 'nowrap', text: '上次切换没有完成，也没能自动恢复。' },
      { kind: 'nowrap', text: '数据和会话都还在。' },
    ],
  )
  assert.equal(zhUnrecovered.showTrack, false)
  assert.equal(zhUnrecovered.showRetry, true)
  assert.equal(zhUnrecovered.showHelp, false)
  assert.equal(zhUnrecovered.origin, null)

  const enUnrecovered = projectBootstrapCard(
    { phase: 'failed', origin: '', attempt: 0, notice: { code: 'takeover_unrecovered' }, retryable: true },
    en,
  )
  assert.equal(enUnrecovered.message, en.notices.takeover_unrecovered.do)
  assert.equal(enUnrecovered.hint, en.notices.takeover_unrecovered.why)
  assert.equal(enUnrecovered.messageParts.some((part) => part.kind === 'command' && part.text === 'vibe start'), true)
  assert.equal(enUnrecovered.showTrack, false)
  assert.equal(enUnrecovered.showRetry, true)
  assert.equal(enUnrecovered.origin, null)
})
