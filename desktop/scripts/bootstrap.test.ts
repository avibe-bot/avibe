import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'

import { bootstrapCardMarkup } from '../../ui/src/desktop/bootstrapDom.ts'
import {
  INSTALL_SCRIPT_COMMAND,
  NOTICE_CODES,
  WINDOWS_INSTALL_SCRIPT_COMMAND,
  projectBootstrapCard,
  selectBootstrapPlatform,
  type BootstrapCatalog,
  type BootstrapPlatform,
} from '../../ui/src/desktop/bootstrapView.ts'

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

test('interrupted_first_start projects exact copy and selectable mono path in zh and en on macOS and Windows', async () => {
  const [en, zh, locked] = await Promise.all([loadCatalog('en'), loadCatalog('zh'), loadLockedCopy()])
  const origin = 'http://127.0.0.1:5123'

  for (const [platform, path] of [
    ['macos', '/Users/alex/.avibe/state/vibe.sqlite'],
    ['windows', 'C:\\Users\\alex\\.avibe\\state\\vibe.sqlite'],
  ] as const) {
    for (const [locale, catalog] of [['en', en], ['zh', zh]] as const) {
      const view = projectBootstrapCard(
        {
          phase: 'failed',
          origin,
          attempt: 1,
          notice: { code: 'interrupted_first_start', path },
          retryable: true,
        },
        catalog,
        { platform },
      )
      assert.equal(view.message, locked.get(`bootstrap.interrupted_first_start.${locale}`))
      assert.equal(view.hint, null)
      assert.equal(view.showHint, false)
      assert.equal(view.showTrack, false)
      assert.equal(view.showRetry, true)
      assert.equal(view.showHelp, false)
      assert.equal(view.origin, path)
      assert.equal(view.documentTitle, catalog.notRunningTitle)
    }
  }

  // Missing or unsafe path falls back safely instead of rendering a half-sentence or raw control chars.
  for (const badPath of [undefined, '', '/tmp/bad\npath']) {
    const fallback = projectBootstrapCard(
      {
        phase: 'failed',
        origin,
        attempt: 1,
        notice: badPath === undefined ? { code: 'interrupted_first_start' } : { code: 'interrupted_first_start', path: badPath },
        retryable: true,
      },
      en,
    )
    assert.equal(fallback.message, en.genericFailure)
    assert.equal(fallback.origin, origin)
  }

  // Older App fallback (runtime_not_ready -> runtime_discovery_failed) and other failures remain unchanged.
  const olderFallback = projectBootstrapCard(
    { phase: 'failed', origin, attempt: 1, notice: { code: 'runtime_discovery_failed' }, retryable: true },
    en,
  )
  assert.equal(olderFallback.message, en.notices.runtime_discovery_failed)
  assert.equal(olderFallback.origin, origin)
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

  const unrecoveredCases = [
    {
      code: 'takeover_unrecovered_cli' as const,
      retryable: true,
      expectCommandToken: 'vibe start',
      expectOrigin: null,
    },
    {
      code: 'takeover_unrecovered_desktop' as const,
      retryable: false,
      expectCommandToken: null,
      expectOrigin: null,
    },
    {
      code: 'takeover_unrecovered_reinstall' as const,
      retryable: true,
      expectCommandToken: 'vibe start',
      expectOrigin: INSTALL_SCRIPT_COMMAND,
    },
  ]

  for (const item of unrecoveredCases) {
    const zhView = projectBootstrapCard(
      { phase: 'failed', origin: '', attempt: 0, notice: { code: item.code }, retryable: item.retryable },
      zh,
    )
    assert.equal(zhView.message, locked.get(`bootstrap.${item.code}.do.zh`))
    assert.equal(zhView.hint, locked.get(`bootstrap.${item.code}.why.zh`))
    assert.deepEqual(
      zhView.hintParts,
      [
        { kind: 'nowrap', text: '上次切换没有完成，也没能自动恢复。' },
        { kind: 'nowrap', text: '数据和会话都还在。' },
      ],
    )
    if (item.expectCommandToken) {
      assert.equal(
        zhView.messageParts.some((part) => part.kind === 'command' && part.text === item.expectCommandToken),
        true,
      )
    }
    assert.equal(zhView.showTrack, false)
    assert.equal(zhView.showRetry, item.retryable)
    assert.equal(zhView.showHelp, false)
    assert.equal(zhView.showActions, item.retryable)
    assert.equal(zhView.origin, item.expectOrigin)

    const enView = projectBootstrapCard(
      { phase: 'failed', origin: '', attempt: 0, notice: { code: item.code }, retryable: item.retryable },
      en,
    )
    assert.equal(enView.message, locked.get(`bootstrap.${item.code}.do.en`))
    assert.equal(enView.hint, locked.get(`bootstrap.${item.code}.why.en`))
    assert.equal(enView.showTrack, false)
    assert.equal(enView.showRetry, item.retryable)
    assert.equal(enView.showActions, item.retryable)
    assert.equal(enView.origin, item.expectOrigin)
  }

  // Pin both canonical install one-liners against README, public install doc, and installer guard workflow.
  const [readme, installDoc, installerGuard] = await Promise.all([
    readFile(new URL('../../README.md', import.meta.url), 'utf8'),
    readFile(new URL('../../docs/INSTALL_FOR_AI.md', import.meta.url), 'utf8'),
    readFile(new URL('../../.github/workflows/installer-guard.yml', import.meta.url), 'utf8'),
  ])
  assert.ok(installDoc.includes(INSTALL_SCRIPT_COMMAND), 'INSTALL_SCRIPT_COMMAND must match docs/INSTALL_FOR_AI.md')
  assert.ok(installerGuard.includes(INSTALL_SCRIPT_COMMAND), 'INSTALL_SCRIPT_COMMAND must match installer-guard.yml')
  assert.ok(readme.includes(WINDOWS_INSTALL_SCRIPT_COMMAND), 'WINDOWS_INSTALL_SCRIPT_COMMAND must match README.md')
  assert.ok(installDoc.includes(WINDOWS_INSTALL_SCRIPT_COMMAND), 'WINDOWS_INSTALL_SCRIPT_COMMAND must match docs/INSTALL_FOR_AI.md')
  assert.ok(installerGuard.includes(WINDOWS_INSTALL_SCRIPT_COMMAND), 'WINDOWS_INSTALL_SCRIPT_COMMAND must match installer-guard.yml')
})

test('platform-picked takeover cards serve bash on macOS/Linux, PowerShell on Windows, and never mention bash or curl on Windows', async () => {
  const [en, zh, locked] = await Promise.all([loadCatalog('en'), loadCatalog('zh'), loadLockedCopy()])

  assert.equal(selectBootstrapPlatform({ platform: 'MacIntel' }), 'macos')
  assert.equal(selectBootstrapPlatform({ platform: 'Linux x86_64' }), 'linux')
  assert.equal(selectBootstrapPlatform({ userAgentData: { platform: 'Windows' }, platform: 'Win32' }), 'windows')
  assert.equal(selectBootstrapPlatform({ platform: 'Win32' }), 'windows')
  assert.equal(selectBootstrapPlatform({ userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)' }), 'windows')
  assert.equal(selectBootstrapPlatform({}), undefined)

  const reinstallStatus = {
    phase: 'failed' as const,
    origin: '',
    attempt: 0,
    notice: { code: 'takeover_unrecovered_reinstall' },
    retryable: true,
  }
  const desktopStatus = {
    phase: 'failed' as const,
    origin: '',
    attempt: 0,
    notice: { code: 'takeover_unrecovered_desktop' },
    retryable: false,
  }

  for (const platform of ['macos', 'linux', undefined] as Array<BootstrapPlatform | undefined>) {
    for (const [locale, catalog] of [['en', en], ['zh', zh]] as const) {
      const reinstall = projectBootstrapCard(reinstallStatus, catalog, { platform })
      assert.equal(reinstall.origin, INSTALL_SCRIPT_COMMAND)
      assert.equal(reinstall.message, locked.get(`bootstrap.takeover_unrecovered_reinstall.do.${locale}`))
      const desktop = projectBootstrapCard(desktopStatus, catalog, { platform })
      assert.equal(desktop.message, locked.get(`bootstrap.takeover_unrecovered_desktop.do.${locale}`))
    }
  }

  for (const [locale, catalog] of [['en', en], ['zh', zh]] as const) {
    const reinstall = projectBootstrapCard(reinstallStatus, catalog, { platform: 'windows' })
    assert.equal(reinstall.origin, WINDOWS_INSTALL_SCRIPT_COMMAND)
    assert.equal(reinstall.message, locked.get(`bootstrap.takeover_unrecovered_reinstall.doWindows.${locale}`))
    assert.equal(reinstall.hint, locked.get(`bootstrap.takeover_unrecovered_reinstall.why.${locale}`))
    assert.equal(
      reinstall.messageParts.some((part) => part.kind === 'command' && part.text === 'vibe start'),
      true,
    )

    const desktop = projectBootstrapCard(desktopStatus, catalog, { platform: 'windows' })
    assert.equal(desktop.origin, null)
    assert.equal(desktop.message, locked.get(`bootstrap.takeover_unrecovered_desktop.doWindows.${locale}`))
    assert.equal(desktop.hint, locked.get(`bootstrap.takeover_unrecovered_desktop.why.${locale}`))
  }

  for (const catalog of [en, zh]) {
    for (const code of NOTICE_CODES) {
      const notice = code === 'ready_timeout'
        ? { code, seconds: 60 }
        : code === 'insufficient_disk_space'
          ? { code, need_bytes: 1_000_000_000, path: 'C:\\Users\\Alice\\.avibe\\state', nothing_changed: true }
          : code === 'interrupted_first_start'
            ? { code, path: 'C:\\Users\\Alice\\.avibe\\state\\vibe.sqlite' }
            : { code }
      const view = projectBootstrapCard(
        { phase: 'failed', origin: 'http://127.0.0.1:5123', attempt: 1, notice, retryable: true },
        catalog,
        { platform: 'windows', slow: true },
      )
      const combined = `${view.message}\n${view.hint ?? ''}\n${view.origin ?? ''}\n${view.documentTitle}`
      assert.doesNotMatch(combined, /\bbash\b|\bcurl\b/i, `Windows card for ${code} must not mention bash or curl`)
    }
  }
})
