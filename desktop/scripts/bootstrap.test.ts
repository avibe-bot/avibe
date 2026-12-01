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
