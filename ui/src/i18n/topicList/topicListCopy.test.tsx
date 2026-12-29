// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { createInstance, type BackendModule } from 'i18next';
import { useState } from 'react';
import { I18nextProvider, initReactI18next, useTranslation } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../en.json';
import zh from '../zh.json';
import { recordBootSession } from '../../lib/bootSession';
import { normalizeSessionInfo } from '../../lib/sessionInfo';
import topicListEn from './en.json';
import topicListZh from './zh.json';
import {
  applyTopicListCopySync,
  isTopicListCopyEnabled,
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

  it('retries cleanly after a failed overlay read instead of trusting i18next state -1', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    let overlayAttempts = 0;
    const reads: string[] = [];
    const backend: BackendModule = {
      type: 'backend',
      init() {},
      read(lng, ns, callback) {
        reads.push(`${lng}|${ns}`);
        if (ns === 'translation') {
          callback(null, lng === 'zh' ? zh : en);
          return;
        }
        if (ns === TOPIC_LIST_NS) {
          overlayAttempts += 1;
          if (overlayAttempts === 1) {
            callback(new Error('transient chunk error'), false);
            return;
          }
          callback(null, lng === 'zh' ? topicListZh : topicListEn);
          return;
        }
        callback(null, {});
      },
    };

    const instance = createInstance();
    await instance.use(backend).init({
      lng: 'zh',
      ns: ['translation'],
      defaultNS: 'translation',
      fallbackLng: { zh: [], default: ['en'] },
    });

    // First attempt fails: returns false, stays disabled, shipped words remain.
    expect(await preloadTopicListCopy(instance)).toBe(false);
    expect(isTopicListCopyEnabled(instance)).toBe(false);
    expect(instance.hasResourceBundle('zh', TOPIC_LIST_NS)).toBe(false);
    expect(instance.t('chat.untitled')).toBe(zh.chat.untitled);

    // Second attempt must force a real retry via reloadResources and succeed.
    expect(await preloadTopicListCopy(instance)).toBe(true);
    expect(overlayAttempts).toBe(2);
    expect(instance.hasResourceBundle('zh', TOPIC_LIST_NS)).toBe(true);
    applyTopicListCopySync(true, instance);
    expect(isTopicListCopyEnabled(instance)).toBe(true);
    expect(instance.t('chat.untitled')).toBe(topicListZh.chat.untitled);
    warnSpy.mockRestore();
  });

  it('recovers when the other language overlay fails during a language switch and a later check repairs an open page', async () => {
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    let enOverlayAttempts = 0;
    const backend: BackendModule = {
      type: 'backend',
      init() {},
      read(lng, ns, callback) {
        if (ns === 'translation') {
          callback(null, lng === 'zh' ? zh : en);
          return;
        }
        if (ns === TOPIC_LIST_NS) {
          if (lng === 'en') {
            enOverlayAttempts += 1;
            if (enOverlayAttempts === 1) {
              callback(new Error('en overlay network error'), false);
              return;
            }
          }
          callback(null, lng === 'zh' ? topicListZh : topicListEn);
          return;
        }
        callback(null, {});
      },
    };

    const instance = createInstance();
    await instance.use(backend).use(initReactI18next).init({
      lng: 'zh',
      ns: ['translation'],
      defaultNS: 'translation',
      fallbackLng: { zh: [], default: ['en'] },
    });

    await setTopicListCopyEnabled(true, instance);

    const OpenPage = () => {
      const { t } = useTranslation();
      return <span data-testid="page-title">{t('chat.untitled')}</span>;
    };

    render(
      <I18nextProvider i18n={instance}>
        <OpenPage />
      </I18nextProvider>,
    );
    expect(screen.getByTestId('page-title').textContent).toBe(topicListZh.chat.untitled);

    // Language switch to English where en|topicList fails: old English word shows
    // and isTopicListCopyEnabled reports false so the next session check will repair it.
    await act(async () => {
      await instance.changeLanguage('en');
    });
    expect(screen.getByTestId('page-title').textContent).toBe(en.chat.untitled);
    expect(isTopicListCopyEnabled(instance)).toBe(false);

    // Later session check runs the exact AuthGuard flow (preload + apply):
    // fetches en|topicList and emits languageChanged so the open page updates.
    expect(await preloadTopicListCopy(instance)).toBe(true);
    act(() => {
      applyTopicListCopySync(true, instance);
    });
    expect(enOverlayAttempts).toBe(2);
    expect(isTopicListCopyEnabled(instance)).toBe(true);
    expect(screen.getByTestId('page-title').textContent).toBe(topicListEn.chat.untitled);
    warnSpy.mockRestore();
  });

  it('succeeds when an unrelated namespace fails concurrently during preload', async () => {
    let releaseOther!: () => void;
    let releaseOverlay!: () => void;
    const backend: BackendModule = {
      type: 'backend',
      init() {},
      read(lng, ns, callback) {
        if (ns === 'translation') {
          callback(null, lng === 'zh' ? zh : en);
          return;
        }
        if (ns === 'vaults') {
          releaseOther = () => callback(new Error('unrelated surface failed'), false);
          return;
        }
        if (ns === TOPIC_LIST_NS) {
          releaseOverlay = () => callback(null, lng === 'zh' ? topicListZh : topicListEn);
          return;
        }
        callback(null, {});
      },
    };

    const instance = createInstance();
    await instance.use(backend).init({
      lng: 'zh',
      ns: ['translation'],
      defaultNS: 'translation',
      fallbackLng: { zh: [], default: ['en'] },
    });

    // Both namespaces load at once; the unrelated 'vaults' read fails while topicList succeeds.
    const unrelated = new Promise<void>((resolve) => {
      void instance.loadNamespaces('vaults', () => resolve());
    });
    const preloading = preloadTopicListCopy(instance);
    releaseOther();
    releaseOverlay();
    await unrelated;

    expect(await preloading).toBe(true);
    expect(instance.hasResourceBundle('zh', TOPIC_LIST_NS)).toBe(true);
    applyTopicListCopySync(true, instance);
    expect(instance.t('chat.untitled')).toBe(topicListZh.chat.untitled);
  });

  it('drops topicList from options.ns on an abandoned preload so later language switches fetch nothing', async () => {
    const reads: string[] = [];
    const backend: BackendModule = {
      type: 'backend',
      init() {},
      read(lng, ns, callback) {
        reads.push(`${lng}|${ns}`);
        if (ns === 'translation') callback(null, lng === 'zh' ? zh : en);
        else if (ns === TOPIC_LIST_NS) callback(null, lng === 'zh' ? topicListZh : topicListEn);
        else callback(null, {});
      },
    };

    const instance = createInstance();
    await instance.use(backend).init({
      lng: 'zh',
      ns: ['translation'],
      defaultNS: 'translation',
      fallbackLng: { zh: [], default: ['en'] },
    });

    expect(await preloadTopicListCopy(instance)).toBe(true);
    // Abandon before activating.
    applyTopicListCopySync(false, instance);
    expect(isTopicListCopyEnabled(instance)).toBe(false);

    await instance.changeLanguage('en');
    expect(reads).not.toContain('en|topicList');
    expect(instance.t('chat.untitled')).toBe(en.chat.untitled);
  });

  it('cancels a pending activation when disabled mid-load and handles language switch mid-preload', async () => {
    let releaseZhOverlay!: () => void;
    let releaseEnOverlay!: () => void;
    const backend: BackendModule = {
      type: 'backend',
      init() {},
      read(lng, ns, callback) {
        if (ns === 'translation') {
          callback(null, lng === 'zh' ? zh : en);
          return;
        }
        if (ns === TOPIC_LIST_NS) {
          if (lng === 'zh') {
            releaseZhOverlay = () => callback(null, topicListZh);
            return;
          }
          releaseEnOverlay = () => callback(null, topicListEn);
          return;
        }
        callback(null, {});
      },
    };

    const instance = createInstance();
    await instance.use(backend).init({
      lng: 'zh',
      ns: ['translation'],
      defaultNS: 'translation',
      fallbackLng: { zh: [], default: ['en'] },
    });

    // 1. Disabled while setTopicListCopyEnabled(true) is still awaiting chunk.
    const enabling = setTopicListCopyEnabled(true, instance);
    applyTopicListCopySync(false, instance);
    releaseZhOverlay();
    await enabling;
    expect(isTopicListCopyEnabled(instance)).toBe(false);
    expect(instance.t('chat.untitled')).toBe(zh.chat.untitled);

    // 2. Language switch while enabling: both locales load and the switched locale lands overlaid.
    const enablingAgain = setTopicListCopyEnabled(true, instance);
    const switching = instance.changeLanguage('en');
    releaseEnOverlay();
    await Promise.all([enablingAgain, switching]);
    expect(isTopicListCopyEnabled(instance)).toBe(true);
    expect(instance.language).toBe('en');
    expect(instance.t('chat.untitled')).toBe(topicListEn.chat.untitled);
  });

  it('keeps English-only overrides from bleeding into Chinese on static two-language instances (fallbackLng: en)', async () => {
    const instance = createInstance();
    await instance.init({
      lng: 'zh',
      fallbackLng: 'en',
      resources: {
        en: { translation: en },
        zh: { translation: zh },
      },
    });

    await setTopicListCopyEnabled(true, instance);
    expect(instance.t('pet.stack.expand', { count: 3, displayCount: '3' })).toBe('展开 3 张卡片');
    expect(instance.t('settings.backends.testConnectionSubtitle')).toBe(zh.settings.backends.testConnectionSubtitle);
    expect(instance.t('chat.find.menuAction')).toBe(zh.chat.find.menuAction);
    expect(instance.t('harness.createDialog.body')).toBe(zh.harness.createDialog.body);

    await instance.changeLanguage('en');
    expect(instance.t('pet.stack.expand', { count: 3, displayCount: '3' })).toBe('Expand 3 conversation cards');
    expect(instance.t('chat.find.menuAction')).toBe('Find in conversation');
  });

  it('flips React list state and words together in one commit with zero mixed renders', async () => {
    const instance = createInstance();
    await instance.use(initReactI18next).init({
      lng: 'zh',
      fallbackLng: false,
      resources: {
        zh: { translation: zh },
        en: { translation: en },
      },
    });

    const commits: Array<[boolean, string]> = [];
    let setEnabled!: (next: boolean) => void;

    const Probe = () => {
      const [on, setOn] = useState(false);
      setEnabled = setOn;
      const { t } = useTranslation();
      const label = t('workbench.nav.newChat');
      commits.push([on, label]);
      return (
        <div>
          <span data-testid="state">{on ? 'on' : 'off'}</span>
          <span data-testid="new-chat">{label}</span>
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
    expect(screen.getByTestId('new-chat').textContent).toBe(zh.workbench.nav.newChat);

    act(() => {
      applyTopicListCopySync(true, instance);
      setEnabled(true);
    });
    expect(screen.getByTestId('state').textContent).toBe('on');
    expect(screen.getByTestId('new-chat').textContent).toBe(topicListZh.workbench.nav.newChat);
    expect(screen.getByTestId('vault').textContent).toBe(topicListZh.vaults.approval.thisSessionOnly);

    act(() => {
      applyTopicListCopySync(false, instance);
      setEnabled(false);
    });
    expect(screen.getByTestId('state').textContent).toBe('off');
    expect(screen.getByTestId('new-chat').textContent).toBe(zh.workbench.nav.newChat);
    expect(screen.getByTestId('vault').textContent).toBe(zh.vaults.approval.thisSessionOnly);

    // Every committed render must hold a matching pair (never list-on with old words or vice versa).
    for (const [on, label] of commits) {
      expect(label).toBe(on ? topicListZh.workbench.nav.newChat : zh.workbench.nav.newChat);
    }
  });
});

// First-version Web UI catalog audit: with the topicList switch on, no page of
// the first version may still say 会话 or Session, except the short allowlist
// below and the three explicitly out-of-scope prefixes.
const OUT_OF_SCOPE_PREFIXES: Record<string, string> = {
  'settings.experimental.': 'deferred experimental pages (0 refs outside components/settings/experimental/)',
  'desktopBootstrap.': 'standalone desktop bootstrap bundles shipped copy directly and does not read the Web UI overlay',
  'browserExtensionPopup.': 'standalone browser extension popup bundles shipped copy directly and does not read the Web UI overlay',
};

const ALLOWED_SESSION_WORDING: Record<string, string> = {
  // Archiving is for Sessions. A topic with a partner is ended instead (owner, 2026-12-26), and the two are not one word.
  'workbench.sessionArchive': 'an ordinary Session',
  'workbench.archiveSession.permanent.title': 'an ordinary Session',
  'workbench.archiveSession.permanent.body': 'an ordinary Session',
  'workbench.archiveSession.permanent.noReclaim': 'an ordinary Session',
  'errors.session_archived': 'an ordinary Session',
  'chat.archived.sendBlocked': 'an ordinary Session',
  'chat.archived.editBlockedReversible': 'an ordinary Session',
  'workbench.search.includeArchived': 'archived Sessions; ended topics are always found',
  'settings.shortcuts.builtIn.archiveConversation': 'one chord for both',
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
  // Partner card row linking to running Agent sessions (/agents?tab=running; texts-1942.md #3)
  'contacts.card.runningSessions': 'partner card running Agent sessions row',
  'summary.tipThread': 'IM Thread = session tip',
  'summary.tipThreadDesc': 'IM Thread = session description',
  // Technical Session ID (explicitly kept unchanged per rule)
  'showPages.detail.session': 'technical Session ID label',
  'chat.missingSessionId': 'URL session id parameter error',
  // Legacy Projects-list group shown only while the topic-list switch is off
  'workbench.unscopedSessions.title': 'legacy Not in a Project group title (switch off only)',
};

const flattenLeaves = (node: Record<string, unknown>, prefix = ''): [string, string][] =>
  Object.entries(node).flatMap(([key, value]) => {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      return flattenLeaves(value as Record<string, unknown>, path);
    }
    return typeof value === 'string' ? [[path, value]] : [];
  });

const isOutOfScopeKey = (key: string): boolean =>
  Object.keys(OUT_OF_SCOPE_PREFIXES).some((prefix) => key.startsWith(prefix));

describe('first-version catalog has no leftover 会话 / Session when the switch is on', () => {
  it('clears 会话 and Session across every non-deferred Web UI key in both zh and en except ALLOWED_SESSION_WORDING', async () => {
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
        if (isOutOfScopeKey(key)) continue;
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
