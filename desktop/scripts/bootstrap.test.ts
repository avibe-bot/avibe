import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { test } from 'node:test'

import { bootstrapCardMarkup } from '../../ui/src/desktop/bootstrapDom.ts'
import { projectBootstrapCard, type BootstrapCatalog } from '../../ui/src/desktop/bootstrapView.ts'

async function loadCatalog(locale: 'en' | 'zh'): Promise<BootstrapCatalog> {
  const source = await readFile(new URL(`../../ui/src/i18n/${locale}.json`, import.meta.url), 'utf8')
  return JSON.parse(source).desktopBootstrap as BootstrapCatalog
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
  const [en, zh] = await Promise.all([loadCatalog('en'), loadCatalog('zh')])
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
  assert.equal(unchanged.message, 'Free at least 2.2 GB on the disk that holds the location below, then choose Try again.')
  assert.equal(unchanged.hint, "This update needs room for the database first, and there isn't enough. Avibe didn't start and nothing was changed.")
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
  assert.equal(recovered.message, '请在下面这个位置所在的磁盘上腾出至少 0.1 GB，然后点「重试」。')
  assert.equal(recovered.hint, '这次更新需要先给数据库留出空间，现在不够。Avibe 没有启动。')
  assert.equal(recovered.origin, path)

  const legacy = projectBootstrapCard(
    { phase: 'failed', origin, attempt: 1, notice: { code: 'runtime_not_ready' }, retryable: true },
    en,
  )
  assert.equal(legacy.message, en.genericFailure)
  assert.equal(legacy.hint, null)
  assert.equal(legacy.origin, origin)
})
