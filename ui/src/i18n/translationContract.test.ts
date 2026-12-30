import type { ComponentProps } from 'react';
import type { TFunction } from 'i18next';
import { createInstance } from 'i18next';
import { describe, expect, it } from 'vitest';
import type { ProxyUrlField } from '../components/shared/ProxyUrlField';
import type { AppDefinition } from '../apps/registry';
import type { SourceStatePresentation } from '../components/settings/models/sourceStatePresentation';
import { FilesApiError, fileBrowserErrorMessage } from '../lib/filesApi';
import { platformText } from '../lib/platforms';
import { desktopEn as en, desktopZh as zh } from './desktop';
import type { TranslationKey, TranslationPrefix } from './types';
import type { ResourceTextPaths, TranslationPaths } from './resourceTypes';
import baseEn from './en.json';
import baseZh from './zh.json';
import type accountEn from './desktop/en.json';

// Compiled by typecheck:tests, not executed. These are real consuming prop/data
// types: broadening a carrier or t makes an expect-error unused and fails CI.
function compilerContract(t: TFunction, key: TranslationKey) {
  const proxy: ComponentProps<typeof ProxyUrlField> = {
    value: '', onChange: () => {}, labelKey: 'common.proxyUrl', hintKey: 'common.proxyUrlHint',
  };
  // @ts-expect-error typo in an actual component carrier
  proxy.labelKey = 'common.proxyUrll';
  // @ts-expect-error object prefixes cannot be rendered labels
  proxy.labelKey = 'common';
  const app: Pick<AppDefinition, 'titleKey'> = { titleKey: 'apps.fileBrowser.label' };
  // @ts-expect-error typo in the app registry data contract
  app.titleKey = 'apps.fileBrowser.lable';
  const state: Pick<SourceStatePresentation, 'key'> = { key: 'settings.models.upstream.state.standby' };
  // @ts-expect-error a source label must be a text leaf
  state.key = 'settings.models';
  const module: { i18nPrefix: TranslationPrefix<'title'> & TranslationPrefix<'description'> } = { i18nPrefix: 'liveActivity' };
  // @ts-expect-error prefix lacks both required text children
  module.i18nPrefix = 'common';
  // @ts-expect-error a plural-only family requires count, so is not a plain label
  proxy.labelKey = 'settings.models.gateway.agentIssues.summary';
  proxy.labelKey = 'settings.models.gateway.agentIssues.summary_one';
  const text: string = t(key);
  const title: string = t(`${module.i18nPrefix}.title`);
  const plural: string = t('settings.models.gateway.agentIssues.summary', { count: 2 });
  // @ts-expect-error string resource cannot satisfy the real list consumption
  t('common.save', { returnObjects: true }).map((line: string) => line);
  // @ts-expect-error object resource cannot satisfy the real list consumption
  t('common', { returnObjects: true }).map((line: string) => line);
  // @ts-expect-error unknown direct name needs an explicit fallback
  t('common.svae');
  // @ts-expect-error object prefix cannot be translated as plain text without returnObjects
  t('common');
  // @ts-expect-error unknown returnObjects key needs an explicit fallback
  t('common.svae', { returnObjects: true });
  const fallback: string = t('deliberately.absent', { defaultValue: 'Fallback' });
  const parent: string = t('settings.models.addKey.field.vendor');
  const child: string = t('settings.models.addKey.field.vendor.search');
  // @ts-expect-error dotted copy is a string, never String.search
  t('settings.models.addKey.field.vendor.search')('query');
  // @ts-expect-error dotted copy must not acquire String.search's callable signature
  const method: (query: string | RegExp) => number = t('settings.models.addKey.field.vendor.search');
  // @ts-expect-error no phantom string-method descendants
  t('settings.models.addKey.field.vendor.toUpperCase');
  // @ts-expect-error no phantom descendants under a literal dotted key
  t('settings.models.addKey.field.vendor.search.typo');
  const moveNotInList: string = t('errors.not_in_list');
  const moveProjectArchived: string = t('errors.move_project_archived');
  const moveFailed: string = t('errors.move_failed');
  const moveRefused: string = t('errors.move_refused');
  return [
    proxy, app, state, text, title, plural, fallback, parent, child, method,
    moveNotInList, moveProjectArchived, moveFailed, moveRefused,
  ];
}
void compilerContract;

const collision = { leaf: { title: 'Nested' }, 'leaf.title': ['Literal'] };
const reverseCollision = {
  list: { title: ['Nested'] },
  'list.title': 'Literal',
  nested: { title: { sub: 'Deep' } },
  'nested.title': 'Literal',
};
function collisionContract(
  value: TranslationPaths<typeof collision>['leaf.title'],
  nestedText: ResourceTextPaths<typeof collision>,
  reverseText: ResourceTextPaths<typeof reverseCollision>,
  disjointBundles: keyof typeof baseEn & keyof typeof accountEn,
) {
  const text: string = value;
  const nestedLeaf: 'leaf.title' = nestedText;
  const reverseLeaf: 'nested.title.sub' = reverseText;
  const noOverlap: never = disjointBundles;
  // @ts-expect-error nested path wins: the literal sibling cannot make this an array
  value.map((line: string) => line);
  return [text, nestedLeaf, reverseLeaf, noOverlap];
}
void collisionContract;

const translator = (lng: 'en' | 'zh') => {
  const instance = createInstance();
  void instance.init({ lng, fallbackLng: false, resources: { en: { translation: en }, zh: { translation: zh } } });
  return instance;
};

const dottedEntries = (resource: object, prefix = ''): [string, unknown][] =>
  Object.entries(resource).flatMap(([key, value]) => [
    ...(key.includes('.') ? [[`${prefix}${key}`, value] as [string, unknown]] : []),
    ...(value && typeof value === 'object' && !Array.isArray(value) ? dottedEntries(value, `${prefix}${key}.`) : []),
  ]);

describe('resource type representation and dynamic boundaries', () => {
  it.each(['en', 'zh'] as const)('resolves every literal dotted sibling in %s', (lng) => {
    const instance = translator(lng);
    const entries = dottedEntries(lng === 'en' ? en : zh);
    expect(entries.length).toBeGreaterThan(0);
    for (const [key, value] of entries) {
      expect(instance.t(key, { defaultValue: '', returnObjects: true }), key).toEqual(value);
    }
    expect(instance.t('settings.models.addKey.field.vendor')).toEqual((lng === 'en' ? en : zh).settings.models.addKey.field.vendor);
    expect(instance.t('common', { returnObjects: true }).save).toEqual((lng === 'en' ? en : zh).common.save);
  });

  it.each(['en', 'zh'] as const)('carries the config-read status through localized copy in %s', (lng) => {
    const bundle = lng === 'en' ? en : zh;
    const rendered = translator(lng).t('onboarding.connection.readFailedStatus', { status: 500 });
    // Both languages must spend the placeholder: a locale that drops it would show a
    // sentence with no diagnostic, which is what the raw `HTTP 500` fragment replaced.
    expect(rendered).toBe(bundle.onboarding.connection.readFailedStatus.replace('{{status}}', '500'));
    expect(rendered).toContain('500');
  });

  it('matches nested-before-literal collision precedence', () => {
    const instance = createInstance();
    void instance.init({ lng: 'en', resources: { en: { translation: { collision } } } });
    expect(instance.t('collision.leaf.title', { defaultValue: '', returnObjects: true })).toBe('Nested');
  });

  it('keeps absent-key defaults explicit', () => {
    expect(translator('en').t('deliberately.absent', { defaultValue: 'Fallback' })).toBe('Fallback');
  });

  it.each(['en', 'zh'] as const)('resolves file errors and preserves unknown/error-shape fallback in %s', (lng) => {
    const instance = translator(lng);
    expect(fileBrowserErrorMessage(new FilesApiError('not_found', 'raw'), instance.t, 'fallback')).toBe(instance.t('apps.fileBrowser.errors.not_found'));
    expect(fileBrowserErrorMessage(new FilesApiError('future', 'raw'), instance.t, 'fallback')).toBe('raw');
    expect(fileBrowserErrorMessage(new Error('ordinary'), instance.t, 'fallback')).toBe('ordinary');
    expect(fileBrowserErrorMessage(null, instance.t, 'fallback')).toBe('fallback');
    instance.addResourceBundle(lng, 'translation', { apps: { fileBrowser: { errors: { object: { title: 'Object' }, list: ['Array'] } } } }, true, true);
    for (const code of ['object', 'list']) expect(fileBrowserErrorMessage(new FilesApiError(code, 'raw'), instance.t, 'fallback')).toBe('raw');
  });

  it('resolves open platform keys and retains the established key fallback', () => {
    const instance = translator('en');
    expect(platformText(instance.t, 'slack', 'title')).toBe(instance.t('platform.slack.title'));
    expect(platformText(instance.t, 'future', 'title')).toBe('platform.future.title');
    expect(platformText(instance.t, 'slack', 'title', '')).toBe(instance.t('platform.slack.title'));
    expect(platformText(instance.t, 'slack', 'title', 'future.key')).toBe('future.key');
    expect(platformText(instance.t, 'slack', 'title', 'common')).toBe('common');
  });

  it('clears 会话 and Session across every non-deferred Web UI key in both zh and en except ALLOWED_SESSION_WORDING', async () => {
    const OUT_OF_SCOPE_PREFIXES = ['settings.experimental.', 'desktopBootstrap.', 'browserExtensionPopup.'];
    const ALLOWED_SESSION_WORDING: Record<string, string> = {
      'workbench.sessionArchive': 'an ordinary Session',
      'workbench.archiveSession.permanent.title': 'an ordinary Session',
      'workbench.archiveSession.permanent.body': 'an ordinary Session',
      'workbench.archiveSession.permanent.noReclaim': 'an ordinary Session',
      'errors.session_archived': 'an ordinary Session',
      'chat.archived.sendBlocked': 'an ordinary Session',
      'chat.archived.editBlockedReversible': 'an ordinary Session',
      'workbench.search.includeArchived': 'archived Sessions; ended topics are always found',
      'settings.shortcuts.builtIn.archiveConversation': 'one chord for both',
      'errors.stale_login_session': 'macOS login session',
      'errors.outside_gui_session': 'macOS desktop GUI session',
      'workbench.home.computerUse.sessionLockedDetail': 'OS remote/locked desktop session',
      'workbench.home.computerUse.sessionMismatchDetail': 'Windows desktop session',
      'platform.credentialHealth.approvalFailed.no_gui_session': 'macOS desktop GUI session',
      'platform.credentialHealth.approvalFailed.stale_login_session': 'macOS login session',
      'vaults.avaultAuthorization.failed.no_gui_session': 'macOS desktop GUI session',
      'settings.dependencies.items.tmux.detail': 'Web Terminal / tmux session',
      'settings.models.migration.errors.nativeBusy': 'external terminal sessions',
      'apps.terminal.persistent': 'terminal persistent session',
      'apps.terminal.disabled': 'terminal / auth session',
      'apps.terminal.status.closed': 'terminal session closed',
      'errors.remote_access_session_secret_missing': 'remote-access auth session secret',
      'permissions.states.deniedBody': 'authenticated Avibe browser session',
      'settings.backends.claudeInfoHint': 'cached Claude Code CLI session',
      'settings.backends.testFailureSessionCreate': 'OpenCode test session',
      'onboarding.connection.claudeManagedAuth': 'Claude Code auth session',
      'telegramConfig.step4Title': 'Telegram default session behavior',
      'telegramConfig.forumAutoTopicHint': 'Telegram forum session container',
      'channelList.telegramChat': 'Telegram chat/session label',
      'channelList.telegramDiscoveryTitle': 'Telegram discovered sessions',
      'channelList.telegramDiscoveryStats': 'Telegram discovery stats',
      'channelList.telegramDiscoveryEmptyTitle': 'Telegram empty discovery state',
      'channelList.newSessionHint': 'IM /new command session hint',
      'summary.tipStartCommandDesc': 'IM /start command tip',
      'contacts.card.runningSessions': 'partner card running Agent sessions row',
      'summary.tipThread': 'IM Thread = session tip',
      'summary.tipThreadDesc': 'IM Thread = session description',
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

    const unexpected: string[] = [];
    const matchedAllowed = new Set<string>();
    for (const [lng, base] of [
      ['zh', baseZh as Record<string, unknown>],
      ['en', baseEn as Record<string, unknown>],
    ] as const) {
      const instance = createInstance();
      await instance.init({ lng, fallbackLng: false, resources: { [lng]: { translation: base } } });
      for (const [key] of flattenLeaves(base)) {
        if (OUT_OF_SCOPE_PREFIXES.some((prefix) => key.startsWith(prefix))) continue;
        const resolved = instance.t(key, {
          count: key.endsWith('_one') ? 1 : 2,
          defaultValue: '',
          interpolation: { skipOnVariables: true },
        });
        const withoutPlaceholders = resolved.replace(/\{\{[^}]+\}\}/g, '');
        if (!withoutPlaceholders.includes('会话') && !/\b[Ss]essions?\b/.test(withoutPlaceholders)) continue;
        if (key in ALLOWED_SESSION_WORDING) matchedAllowed.add(key);
        else unexpected.push(`${lng}:${key} => ${resolved}`);
      }
    }

    expect(unexpected).toEqual([]);
    expect([...matchedAllowed].sort()).toEqual(Object.keys(ALLOWED_SESSION_WORDING).sort());
  });
});
