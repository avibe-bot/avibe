import i18next from 'i18next';
import { beforeAll, describe, expect, it } from 'vitest';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { formatQuotaNoticeBody } from './quotaNotice';

const notice = (content: Record<string, unknown>) => ({
  type: 'notify', author: 'agent', source: 'agent', content,
  metadata: { event: 'backend_failure', failure_id: 'turn:turn-1', turn_id: 'turn-1' },
});

describe('a provider that could not be reached', () => {
  beforeAll(() => i18next.init({
    lng: 'en', resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false },
  }));

  it.each([
    ['en', "Can't reach Relay. This goes on by itself when it's back.", "Can't reach Relay."],
    ['zh', '连不上 Relay，恢复以后自己接着做。', '连不上 Relay。'],
  ])('says in %s that the chat waits, and then only what was', (language, waits, over) => {
    const t = i18next.getFixedT(language);
    const away = { source: 'Relay', away: true };
    expect(formatQuotaNoticeBody(notice({ quota_notice: { ...away, waiting: true } }), t, language)).toBe(waits);
    expect(formatQuotaNoticeBody(notice({ quota_continuation: { ...away, state: 'pending' } }), t, language)).toBe(waits);
    expect(formatQuotaNoticeBody(notice({ quota_notice: { ...away, waiting: false } }), t, language)).toBe(over);
  });

  it('leaves the words about a quota as they are', () => {
    const text = formatQuotaNoticeBody(notice({ quota_notice: { source: 'Relay', waiting: true } }), i18next.getFixedT('en'), 'en');
    expect(text).toBe('Relay quota used up. This conversation continues by itself when it is back.');
  });
});
