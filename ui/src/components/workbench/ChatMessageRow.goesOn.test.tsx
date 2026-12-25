// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';

import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { InstanceAuthorizationProvider } from '../../context/InstanceAuthorizationProvider';
import { ToastProvider } from '../../context/ToastProvider';
import { groupHarnessRuns } from '../../lib/harnessGroups';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import { MessageRow } from './ChatMessageRow';
import { isMessageRowOffloadEligible } from './useTranscriptRowOffload';

function makeI18n(lng: 'zh' | 'en' = 'zh') {
  const inst = createInstance();
  void inst.use(initReactI18next).init({
    lng,
    fallbackLng: 'en',
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

function makeMessage(over: Partial<WorkbenchMessage> = {}): WorkbenchMessage {
  return {
    id: 'msg_1',
    scope_id: null,
    session_id: 'ses_release',
    platform: 'avibe',
    author: 'harness',
    type: 'harness',
    source: 'harness',
    author_id: null,
    author_name: 'failure_continuation',
    native_message_id: null,
    parent_native_message_id: null,
    text: '[An earlier Turn failed. Continue.]',
    content: {},
    metadata: {},
    created_at: new Date(2026, 11, 24, 14, 5, 0).toISOString(),
    updated_at: new Date(2026, 11, 24, 14, 5, 0).toISOString(),
    delivered_at: null,
    read_at: null,
    ...over,
  };
}

afterEach(() => {
  cleanup();
});

describe('ChatMessageRow: the Session goes on after a failed run', () => {
  const trigger = (id: string) => makeMessage({ id, author_name: 'watch', text: 'CI is green' });

  it.each([
    ['zh', '前面有一轮出错中断了，接着做没做完的。'],
    ['en', 'An earlier run broke off. Finishing what was still open.'],
  ] as const)('says so in one quiet line, never in the words meant for the Agent (%s)', (lng, sentence) => {
    const { container } = render(
      <I18nextProvider i18n={makeI18n(lng)}>
        <ToastProvider>
          <MemoryRouter>
            <InstanceAuthorizationProvider session={normalizeSessionInfo({ remote: false })}>
              <MessageRow message={makeMessage()} messageFontSize={13} />
            </InstanceAuthorizationProvider>
          </MemoryRouter>
        </ToastProvider>
      </I18nextProvider>,
    );
    expect(container.querySelector('[data-quiet-line="failure_continuation"]')?.textContent).toContain(sentence);
    expect(container.querySelectorAll('[data-message-id]')).toHaveLength(1);
    expect(isMessageRowOffloadEligible(makeMessage())).toBe(false);
    expect(screen.queryByText(/Continue\./)).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('stands by itself among the triggers, and stays when they are hidden', () => {
    const rows = [trigger('w1'), makeMessage(), trigger('w2')];
    const shown = (hideHarness: boolean) => groupHarnessRuns(rows, { hasOlder: true, hideHarness })
      .map((item) => (item.kind === 'message' ? item.message.id : item.kind));
    expect(shown(false)).toEqual(['w1', 'msg_1', 'w2']);
    expect(shown(true)).toEqual(['msg_1']);
  });
});
