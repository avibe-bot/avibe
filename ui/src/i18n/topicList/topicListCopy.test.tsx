// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, useTranslation } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../en.json';
import zh from '../zh.json';
import { recordBootSession } from '../../lib/bootSession';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import topicListEn from './en.json';
import topicListZh from './zh.json';
import {
  applyTopicListCopySync,
  preloadTopicListCopy,
  setTopicListCopyEnabled,
  TOPIC_LIST_NS,
} from './index';

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.unstubAllGlobals();
  vi.resetModules();
});

const openWebI18n = async (storedLng: 'en' | 'zh') => {
  window.localStorage.setItem('i18nextLng', storedLng);
  const [{ default: i18n, i18nReady }, topicList, surfaceCopy] = await Promise.all([
    import('../app'),
    import('./index'),
    import('../surfaceCopy'),
  ]);
  await i18nReady;
  return { i18n, topicList, surfaceCopy };
};

describe('topicList second catalog on the Web UI', () => {
  it('stays completely unloaded and identical to shipped copy when the switch is off', async () => {
    const { i18n, topicList } = await openWebI18n('zh');

    expect(topicList.isTopicListCopyEnabled(i18n)).toBe(false);
    expect(i18n.hasResourceBundle('zh', TOPIC_LIST_NS)).toBe(false);
    expect(i18n.hasResourceBundle('en', TOPIC_LIST_NS)).toBe(false);
    expect(i18n.t('chat.untitled')).toBe(zh.chat.untitled);
    expect(i18n.t('vaults.approval.thisSessionOnly', { defaultValue: '' })).toBe('');
    expect(i18n.exists('errors.not_in_list')).toBe(false);

    // Calling disable while already off is a no-op that still downloads nothing.
    await topicList.setTopicListCopyEnabled(false, i18n);
    expect(i18n.hasResourceBundle('zh', TOPIC_LIST_NS)).toBe(false);
  });

  it('loads the active language overlay inside i18nReady when bootSession has topic_list on', async () => {
    recordBootSession(normalizeSessionInfo({ remote: false, instance_kind: 'personal', topic_list: true }));
    const { i18n, topicList } = await openWebI18n('zh');

    // Ready before any React render: no flash of old words, and only zh was fetched.
    expect(topicList.isTopicListCopyEnabled(i18n)).toBe(true);
    expect(i18n.hasResourceBundle('zh', TOPIC_LIST_NS)).toBe(true);
    expect(i18n.hasResourceBundle('en', TOPIC_LIST_NS)).toBe(false);
    expect(i18n.t('chat.untitled')).toBe(topicListZh.chat.untitled);
    expect(i18n.t('vaults.approval.thisSessionOnly')).toBe(topicListZh.vaults.approval.thisSessionOnly);
    expect(i18n.t('errors.not_in_list')).toBe(topicListZh.errors.not_in_list);
    expect(i18n.t('common.save')).toBe(zh.common.save);
  });

  it('supports live preload + atomic apply in both directions, survives lazy surface loads and language switches', async () => {
    const { i18n, topicList, surfaceCopy } = await openWebI18n('zh');

    // Preload fetches the chunk without flipping words prematurely.
    expect(await topicList.preloadTopicListCopy(i18n)).toBe(true);
    expect(topicList.isTopicListCopyEnabled(i18n)).toBe(false);
    expect(i18n.t('chat.untitled')).toBe(zh.chat.untitled);

    // Atomic activation flips words synchronously.
    topicList.applyTopicListCopySync(true, i18n);
    expect(topicList.isTopicListCopyEnabled(i18n)).toBe(true);
    expect(i18n.t('chat.untitled')).toBe(topicListZh.chat.untitled);
    expect(i18n.t('vaults.approval.thisSessionOnly')).toBe(topicListZh.vaults.approval.thisSessionOnly);

    // Loading a lazy surface after activation must not clobber topicList overrides,
    // while unchanged keys in that surface still resolve cleanly.
    await surfaceCopy.loadSurfaceCopy('vaults');
    expect(i18n.t('vaults.approval.thisSessionOnly')).toBe(topicListZh.vaults.approval.thisSessionOnly);
    expect(i18n.t('vaults.title')).toBe(zh.vaults.title);

    // Switching language downloads the other locale's overlay before finishing.
    await i18n.changeLanguage('en');
    expect(i18n.t('chat.untitled')).toBe(topicListEn.chat.untitled);
    expect(i18n.t('vaults.approval.thisSessionOnly')).toBe(topicListEn.vaults.approval.thisSessionOnly);
    expect(i18n.t('errors.move_project_archived')).toBe(topicListEn.errors.move_project_archived);
    expect(i18n.t('errors.move_failed')).toBe(topicListEn.errors.move_failed);
    expect(i18n.t('vaults.hd.wallet.lastSigned', { when: 'now', session: 'alpha' })).toBe('Last signed now · “alpha”');

    // Turning back off returns every word to shipped copy immediately.
    topicList.applyTopicListCopySync(false, i18n);
    expect(topicList.isTopicListCopyEnabled(i18n)).toBe(false);
    expect(i18n.t('chat.untitled')).toBe(en.chat.untitled);
    expect(i18n.t('vaults.approval.thisSessionOnly')).toBe(en.vaults.approval.thisSessionOnly);
    expect(i18n.exists('errors.not_in_list')).toBe(false);
  });

  it('re-renders mounted React consumers in both directions on live toggle', async () => {
    const instance = createInstance();
    await instance.init({
      lng: 'zh',
      fallbackLng: false,
      resources: {
        zh: { translation: zh },
        en: { translation: en },
      },
    });

    const Probe = () => {
      const { t } = useTranslation();
      return (
        <div>
          <span data-testid="new-chat">{t('workbench.nav.newChat')}</span>
          <span data-testid="vault">{t('vaults.approval.thisSessionOnly')}</span>
        </div>
      );
    };

    render(
      <I18nextProvider i18n={instance}>
        <Probe />
      </I18nextProvider>,
    );

    expect(screen.getByTestId('new-chat').textContent).toBe(zh.workbench.nav.newChat);
    expect(screen.getByTestId('vault').textContent).toBe(zh.vaults.approval.thisSessionOnly);

    await preloadTopicListCopy(instance);
    // Still old words until atomic apply.
    expect(screen.getByTestId('new-chat').textContent).toBe(zh.workbench.nav.newChat);

    act(() => {
      applyTopicListCopySync(true, instance);
    });
    expect(screen.getByTestId('new-chat').textContent).toBe(topicListZh.workbench.nav.newChat);
    expect(screen.getByTestId('vault').textContent).toBe(topicListZh.vaults.approval.thisSessionOnly);

    act(() => {
      applyTopicListCopySync(false, instance);
    });
    expect(screen.getByTestId('new-chat').textContent).toBe(zh.workbench.nav.newChat);
    expect(screen.getByTestId('vault').textContent).toBe(zh.vaults.approval.thisSessionOnly);
  });
});

// First-version catalog audit: with the topicList switch on, no page of the
// first version may still say 会话 or Session, except the short allowlist below.
const DEFERRED_PREFIXES = ['settings.experimental.', 'mobileApp.', 'signIn.'] as const;

const ALLOWED_SESSION_WORDING: Record<string, string> = {
  // macOS / Windows OS login & desktop GUI sessions (not Avibe chats)
  'errors.stale_login_session': 'macOS login session',
  'errors.outside_gui_session': 'macOS desktop GUI session',
  'workbench.home.computerUse.sessionLockedDetail': 'OS remote/locked desktop session',
  'workbench.home.computerUse.sessionMismatchDetail': 'Windows desktop session',
  'platform.credentialHealth.approvalFailed.no_gui_session': 'macOS desktop GUI session',
  'platform.credentialHealth.approvalFailed.stale_login_session': 'macOS login session',
  'vaults.avaultAuthorization.failed.no_gui_session': 'macOS desktop GUI session',
  // Terminal & tmux sessions (terminal stays unchanged per rule)
  'settings.dependencies.items.tmux.detail': 'Web Terminal / tmux session',
  'settings.models.migration.errors.nativeBusy': 'external terminal sessions',
  'apps.terminal.persistent': 'terminal persistent session',
  'apps.terminal.disabled': 'terminal / auth session',
  'apps.terminal.status.closed': 'terminal session closed',
  // Auth / remote-access / policy browser session (not a chat)
  'errors.remote_access_session_secret_missing': 'remote-access auth session secret',
  'permissions.states.deniedBody': 'authenticated Avibe browser session',
  // Backend CLI internal / test sessions (not user-facing chats)
  'settings.backends.claudeInfoHint': 'cached Claude Code CLI session',
  'settings.backends.testFailureSessionCreate': 'OpenCode test session',
  'onboarding.connection.claudeManagedAuth': 'Claude Code auth session',
  // IM chat apps (Slack, Telegram, etc. with /new and /resume stay unchanged)
  'telegramConfig.step4Title': 'Telegram default session behavior',
  'telegramConfig.forumAutoTopicHint': 'Telegram forum session container',
  'channelList.telegramChat': 'Telegram chat/session label',
  'channelList.telegramDiscoveryTitle': 'Telegram discovered sessions',
  'channelList.telegramDiscoveryStats': 'Telegram discovery stats',
  'channelList.telegramDiscoveryEmptyTitle': 'Telegram empty discovery state',
  'channelList.newSessionHint': 'IM /new command session hint',
  'summary.tipStartCommandDesc': 'IM /start command tip',
  'summary.tipThread': 'IM Thread = session tip',
  'summary.tipThreadDesc': 'IM Thread = session description',
  // Technical Session ID (explicitly kept unchanged per rule)
  'showPages.detail.session': 'technical Session ID label',
  'chat.missingSessionId': 'URL session id parameter error',
};

const flattenLeaves = (node: Record<string, unknown>, prefix = ''): [string, string][] =>
  Object.entries(node).flatMap(([key, value]) => {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      return flattenLeaves(value as Record<string, unknown>, path);
    }
    return typeof value === 'string' ? [[path, value]] : [];
  });

const isDeferredKey = (key: string): boolean => DEFERRED_PREFIXES.some((prefix) => key.startsWith(prefix));

describe('first-version catalog has no leftover 会话 / Session when the switch is on', () => {
  it('clears 会话 and Session across every non-deferred key in both zh and en except ALLOWED_SESSION_WORDING', async () => {
    const instance = createInstance();
    await instance.init({
      lng: 'zh',
      fallbackLng: false,
      resources: {
        zh: { translation: zh },
        en: { translation: en },
      },
    });
    await setTopicListCopyEnabled(true, instance);

    const unexpected: string[] = [];
    const matchedAllowed = new Set<string>();

    for (const [lng, base] of [
      ['zh', zh as Record<string, unknown>],
      ['en', en as Record<string, unknown>],
    ] as const) {
      await instance.changeLanguage(lng);
      for (const [key] of flattenLeaves(base)) {
        if (isDeferredKey(key)) continue;
        const resolved = instance.t(key, {
          count: key.endsWith('_one') ? 1 : 2,
          defaultValue: '',
          interpolation: { skipOnVariables: true },
        });
        const withoutPlaceholders = resolved.replace(/\{\{[^}]+\}\}/g, '');
        const hasOldWord = withoutPlaceholders.includes('会话') || /\b[Ss]essions?\b/.test(withoutPlaceholders);
        if (!hasOldWord) continue;
        if (key in ALLOWED_SESSION_WORDING) {
          matchedAllowed.add(key);
        } else {
          unexpected.push(`${lng}:${key} => ${resolved}`);
        }
      }
    }

    expect(unexpected).toEqual([]);
    // Every allowlisted key must still match in at least one locale (no stale entries).
    expect([...matchedAllowed].sort()).toEqual(Object.keys(ALLOWED_SESSION_WORDING).sort());
  });
});
