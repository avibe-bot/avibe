// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { applyBootstrapCardView, mountBootstrapCard } from './bootstrapDom';
import {
  localizeNotice,
  projectBootstrapCard,
  selectLocale,
  type BootstrapCatalog,
  type BootstrapStatus,
} from './bootstrapView';

const enCatalog = en.desktopBootstrap as BootstrapCatalog;
const zhCatalog = zh.desktopBootstrap as BootstrapCatalog;
const LOOPBACK_ORIGIN = 'http://127.0.0.1:5123';

function status(overrides: Partial<BootstrapStatus>): BootstrapStatus {
  return {
    phase: 'starting',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'starting' },
    retryable: false,
    ...overrides,
  };
}

describe('projectBootstrapCard', () => {
  it('hides the local address before the first status arrives and while starting or ready', () => {
    const initial = projectBootstrapCard(null, zhCatalog);
    expect(initial.phase).toBe('probing');
    expect(initial.message).toBe(zhCatalog.notices.preparing);
    expect(initial.origin).toBeNull();
    expect(initial.showTrack).toBe(true);
    expect(initial.showActions).toBe(false);

    const activeCases: BootstrapStatus[] = [
      status({ phase: 'probing', origin: '', notice: { code: 'preparing' } }),
      status({ phase: 'probing', origin: LOOPBACK_ORIGIN, notice: { code: 'probing' } }),
      status({ phase: 'starting', origin: LOOPBACK_ORIGIN, notice: { code: 'starting' } }),
      status({ phase: 'starting', origin: 'http://[::1]:5123', notice: { code: 'starting' } }),
      status({ phase: 'ready', origin: LOOPBACK_ORIGIN, notice: { code: 'adopted' } }),
      status({ phase: 'ready', origin: LOOPBACK_ORIGIN, notice: { code: 'ready' } }),
    ];

    for (const current of activeCases) {
      const view = projectBootstrapCard(current, enCatalog);
      expect(view.origin).toBeNull();
      expect(view.showTrack).toBe(true);
      expect(view.showActions).toBe(false);
      expect(view.documentTitle).toBe('Avibe');
    }
  });

  it('shows the slow-start hint only while still starting, without revealing the address', () => {
    expect(projectBootstrapCard(null, zhCatalog, { slow: true }).showHint).toBe(true);
    expect(
      projectBootstrapCard(status({ phase: 'probing', notice: { code: 'probing' } }), zhCatalog, { slow: true }),
    ).toMatchObject({ showHint: true, origin: null });
    expect(
      projectBootstrapCard(status({ phase: 'starting', notice: { code: 'starting' } }), zhCatalog, { slow: true }),
    ).toMatchObject({ showHint: true, origin: null });
    expect(
      projectBootstrapCard(status({ phase: 'ready', notice: { code: 'ready' } }), zhCatalog, { slow: true }),
    ).toMatchObject({ showHint: false, origin: null });
    expect(
      projectBootstrapCard(
        status({ phase: 'failed', notice: { code: 'ready_timeout', seconds: 120 }, retryable: true }),
        zhCatalog,
        { slow: true },
      ).showHint,
    ).toBe(false);
  });

  it('keeps the validated local address on failure states that carry one', () => {
    const timeout = projectBootstrapCard(
      status({ phase: 'failed', notice: { code: 'ready_timeout', seconds: 120 }, retryable: true }),
      zhCatalog,
    );
    expect(timeout).toMatchObject({
      phase: 'failed',
      message: zhCatalog.notices.ready_timeout.replace('{{seconds}}', '120'),
      origin: LOOPBACK_ORIGIN,
      showTrack: false,
      showRetry: true,
      showHelp: false,
      showActions: true,
      documentTitle: zhCatalog.notRunningTitle,
    });

    const ownershipLost = projectBootstrapCard(
      status({ phase: 'failed', notice: { code: 'runtime_ownership_lost' }, retryable: true }),
      enCatalog,
    );
    expect(ownershipLost.origin).toBe(LOOPBACK_ORIGIN);
    expect(ownershipLost.showRetry).toBe(true);
    expect(ownershipLost.showHelp).toBe(false);

    const launcherExited = projectBootstrapCard(
      status({ phase: 'failed', notice: { code: 'launcher_exited' }, retryable: true }),
      enCatalog,
    );
    expect(launcherExited.origin).toBe(LOOPBACK_ORIGIN);
    expect(launcherExited.showRetry).toBe(true);
    expect(launcherExited.showHelp).toBe(true);
    expect(launcherExited.showActions).toBe(true);
  });

  it('hides the address row on failures without a validated origin or when the shell is unavailable', () => {
    for (const code of ['invalid_origin', 'runtime_not_found', 'runtime_install_failed', 'runtime_discovery_failed']) {
      const view = projectBootstrapCard(
        status({ phase: 'failed', origin: '', notice: { code }, retryable: code !== 'invalid_origin' }),
        enCatalog,
      );
      expect(view.origin).toBeNull();
      expect(view.showTrack).toBe(false);
    }

    const whitespaceOrigin = projectBootstrapCard(
      status({ phase: 'failed', origin: '   ', notice: { code: 'runtime_spawn_failed' }, retryable: true }),
      enCatalog,
    );
    expect(whitespaceOrigin.origin).toBeNull();

    const unavailable = projectBootstrapCard(
      status({ phase: 'failed', origin: LOOPBACK_ORIGIN, notice: { code: 'ready_timeout', seconds: 60 }, retryable: true }),
      zhCatalog,
      { slow: true, unavailable: true },
    );
    expect(unavailable).toEqual({
      phase: 'failed',
      message: zhCatalog.shellUnavailable,
      showHint: false,
      showTrack: false,
      origin: null,
      showRetry: false,
      showHelp: false,
      showActions: false,
      documentTitle: zhCatalog.notRunningTitle,
    });
  });
});

describe('selectLocale and localizeNotice', () => {
  it('selects zh or en from navigator languages with en fallback', () => {
    expect(selectLocale(['zh-CN', 'en-US'])).toBe('zh');
    expect(selectLocale(['en-GB', 'zh-Hans'])).toBe('en');
    expect(selectLocale(['fr-FR'])).toBe('en');
  });

  it('falls back to genericFailure for unknown notice codes or invalid timeout seconds', () => {
    expect(localizeNotice({ code: 'unknown_code' }, enCatalog)).toBe(enCatalog.genericFailure);
    expect(localizeNotice({ code: 'ready_timeout' }, enCatalog)).toBe(enCatalog.genericFailure);
    expect(localizeNotice({ code: 'ready_timeout', seconds: -1 }, enCatalog)).toBe(enCatalog.genericFailure);
    expect(localizeNotice({ code: 'ready_timeout', seconds: 45 }, enCatalog)).toBe(
      enCatalog.notices.ready_timeout.replace('{{seconds}}', '45'),
    );
  });
});

describe('mountBootstrapCard and applyBootstrapCardView', () => {
  it('hides the origin row while starting and reveals it only for failures with a validated origin', () => {
    const host = document.createElement('div');
    const card = mountBootstrapCard(host, '/logo.png');

    applyBootstrapCardView(
      card,
      projectBootstrapCard(status({ phase: 'starting', origin: LOOPBACK_ORIGIN, notice: { code: 'starting' } }), zhCatalog),
      zhCatalog,
    );
    expect(card.phaseTarget.dataset.phase).toBe('starting');
    expect(card.originRowEl.hidden).toBe(true);
    expect(card.originEl.textContent).toBe('');
    expect(card.trackEl.hidden).toBe(false);

    applyBootstrapCardView(
      card,
      projectBootstrapCard(
        status({ phase: 'failed', origin: LOOPBACK_ORIGIN, notice: { code: 'ready_timeout', seconds: 120 }, retryable: true }),
        zhCatalog,
      ),
      zhCatalog,
    );
    expect(card.phaseTarget.dataset.phase).toBe('failed');
    expect(card.originRowEl.hidden).toBe(false);
    expect(card.originEl.textContent).toBe(LOOPBACK_ORIGIN);
    expect(card.trackEl.hidden).toBe(true);
    expect(card.actionsEl.hidden).toBe(false);

    applyBootstrapCardView(
      card,
      projectBootstrapCard(status({ phase: 'failed', origin: LOOPBACK_ORIGIN }), zhCatalog, { unavailable: true }),
      zhCatalog,
    );
    expect(card.originRowEl.hidden).toBe(true);
    expect(card.originEl.textContent).toBe('');
  });
});
