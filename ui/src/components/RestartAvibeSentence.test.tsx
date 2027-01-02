/** @vitest-environment jsdom */

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';

import i18n from '../i18n';
import uiEn from '../i18n/en.json';
import uiZh from '../i18n/zh.json';
import { RestartAvibeSentence } from './RestartAvibeSentence';
import {
  SERVICE_RUNTIME_RESTART_PATH,
  parseRestartLinkTemplate,
} from '../lib/restartAvibeSentence';

const here = dirname(fileURLToPath(import.meta.url));
const serverEn = JSON.parse(readFileSync(resolve(here, '../../../vibe/i18n/en.json'), 'utf8'));
const serverZh = JSON.parse(readFileSync(resolve(here, '../../../vibe/i18n/zh.json'), 'utf8'));

afterEach(async () => {
  cleanup();
  await i18n.changeLanguage('en');
});

describe('RestartAvibeSentence', () => {
  it('strips <restart> marks to match both server device.storageWaiting and UI errors.restart_to_link_phone verbatim', () => {
    for (const [lang, ui, server, expectedLabel] of [
      ['en', uiEn, serverEn, 'Restart Avibe once'],
      ['zh', uiZh, serverZh, '重启一次 Avibe'],
    ] as const) {
      const linked = ui.errors.restart_to_link_phone_linked;
      const parts = parseRestartLinkTemplate(linked);
      expect(parts, lang).not.toBeNull();
      expect(parts!.label, lang).toBe(expectedLabel);
      const stripped = `${parts!.before}${parts!.label}${parts!.after}`;
      expect(stripped, `${lang} vs server device.storageWaiting`).toBe(server.device.storageWaiting);
      expect(stripped, `${lang} vs UI errors.restart_to_link_phone`).toBe(ui.errors.restart_to_link_phone);
      expect(ui.errors.restart_to_link_phone, `${lang} plain UI key stays untagged`).not.toContain('<restart>');
      expect(server.device.storageWaiting, `${lang} server key stays untagged`).not.toContain('<restart>');
    }
  });

  it('links only the restart phrase to Settings > Service in both en and zh when linkable inside a router', async () => {
    for (const [lang, full, label] of [
      ['zh', '重启一次 Avibe，手机功能就能用了。', '重启一次 Avibe'],
      ['en', 'Restart Avibe once to use phone features.', 'Restart Avibe once'],
    ] as const) {
      await i18n.changeLanguage(lang);
      const { container, unmount } = render(
        <MemoryRouter>
          <p>
            <RestartAvibeSentence fallback={full} linkable />
          </p>
        </MemoryRouter>,
      );
      expect(container.querySelector('p')?.textContent).toBe(full);
      const link = screen.getByRole('link', { name: label });
      expect(link.getAttribute('href')).toBe(SERVICE_RUNTIME_RESTART_PATH);
      unmount();
    }
  });

  it('falls back to plain text when not linkable, outside a router, in a third language, or on malformed templates', async () => {
    expect(parseRestartLinkTemplate('Restart Avibe once to use phone features.')).toBeNull();
    expect(parseRestartLinkTemplate('<restart></restart> to use phone features.')).toBeNull();
    expect(parseRestartLinkTemplate('<restart>Restart <b>Avibe</b></restart>')).toBeNull();

    // Non-linkable (e.g. non-owner, low_space, Windows unavailable, older server without key).
    const plain = 'Not enough disk space for phone features. Free up space, then restart Avibe once.';
    const { rerender } = render(
      <MemoryRouter>
        <p><RestartAvibeSentence fallback={plain} linkable={false} /></p>
      </MemoryRouter>,
    );
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByText(plain)).toBeTruthy();

    // Third language with no linked template falls back to the plain fallback sentence (never English or broken tags).
    const thirdLangFallback = 'Redémarrez Avibe une fois pour utiliser les fonctions téléphone.';
    await i18n.changeLanguage('fr');
    rerender(
      <MemoryRouter>
        <p><RestartAvibeSentence fallback={thirdLangFallback} linkable /></p>
      </MemoryRouter>,
    );
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByText(thirdLangFallback)).toBeTruthy();
    cleanup();

    // Outside a router: plain text, does not throw.
    await i18n.changeLanguage('en');
    render(<p><RestartAvibeSentence fallback="Restart Avibe once to use phone features." linkable /></p>);
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.getByText('Restart Avibe once to use phone features.')).toBeTruthy();
  });
});
