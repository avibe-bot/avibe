/* @vitest-environment jsdom */
import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import i18next from 'i18next';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { ArchiveUnavailableNotice } from './ArchiveUnavailableNotice';

function makeI18n(lng: 'en' | 'zh') {
  const inst = i18next.createInstance();
  void inst.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

describe('ArchiveUnavailableNotice', () => {
  it('renders nothing when summary is null or has zero affected sessions', () => {
    const i18n = makeI18n('en');
    const { container, rerender } = render(
      <I18nextProvider i18n={i18n}>
        <ArchiveUnavailableNotice summary={null} />
      </I18nextProvider>,
    );
    expect(container.firstChild).toBeNull();
    rerender(
      <I18nextProvider i18n={i18n}>
        <ArchiveUnavailableNotice
          summary={{ code: 'archive_unavailable', affected_session_ids: [], recovery_action: 'restore_matching_archive' }}
        />
      </I18nextProvider>,
    );
    expect(container.firstChild).toBeNull();
  });

  it('renders the exact Product-approved single and multi-session copy in EN and ZH without filenames', () => {
    const enI18n = makeI18n('en');
    const { rerender } = render(
      <I18nextProvider i18n={enI18n}>
        <ArchiveUnavailableNotice
          summary={{ code: 'archive_unavailable', affected_session_ids: ['ses_a'], recovery_action: 'restore_matching_archive' }}
        />
      </I18nextProvider>,
    );
    const singleEn = screen.getByRole('status').textContent ?? '';
    expect(singleEn).toBe(
      "This older conversation can't be read right now: the file that holds it is missing or damaged. A Bot can help you bring it back from a backup.",
    );
    expect(singleEn).not.toContain('archive.sqlite');

    rerender(
      <I18nextProvider i18n={enI18n}>
        <ArchiveUnavailableNotice
          summary={{ code: 'archive_unavailable', affected_session_ids: ['ses_a', 'ses_b'], recovery_action: 'restore_matching_archive' }}
        />
      </I18nextProvider>,
    );
    expect(screen.getByRole('status').textContent).toBe(
      "2 older conversations can't be read right now: the file that holds them is missing or damaged. A Bot can help you bring them back from a backup.",
    );

    const zhI18n = makeI18n('zh');
    rerender(
      <I18nextProvider i18n={zhI18n}>
        <ArchiveUnavailableNotice
          summary={{ code: 'archive_unavailable', affected_session_ids: ['ses_a'], recovery_action: 'restore_matching_archive' }}
        />
      </I18nextProvider>,
    );
    expect(screen.getByRole('status').textContent).toBe(
      '这段旧对话现在读不到：存放它的文件不见了或者坏了。可以请伙伴从备份里找回来。',
    );

    rerender(
      <I18nextProvider i18n={zhI18n}>
        <ArchiveUnavailableNotice
          summary={{ code: 'archive_unavailable', affected_session_ids: ['ses_a', 'ses_b', 'ses_c'], recovery_action: 'restore_matching_archive' }}
        />
      </I18nextProvider>,
    );
    expect(screen.getByRole('status').textContent).toBe(
      '有 3 段旧对话现在读不到：存放它们的文件不见了或者坏了。可以请伙伴从备份里找回来。',
    );
  });
});
