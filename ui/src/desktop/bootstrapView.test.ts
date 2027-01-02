// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { SUPPORT_EMAIL } from '../lib/support';
import { applyBootstrapCardView, mountBootstrapCard } from './bootstrapDom';
import {
  DEFAULT_SUPPORT_EMAIL,
  INSTALL_SCRIPT_COMMAND,
  NOTICE_CODES,
  WINDOWS_INSTALL_SCRIPT_COMMAND,
  installScriptCommand,
  projectBootstrapCard,
  selectBootstrapPlatform,
  selectLocale,
  type BootstrapCatalog,
  type BootstrapPlatform,
  type BootstrapStatus,
} from './bootstrapView';

const enCatalog = en.desktopBootstrap as BootstrapCatalog;
const zhCatalog = zh.desktopBootstrap as BootstrapCatalog;

function loadLockedCopy(): Map<string, string> {
  const source = readFileSync(resolve(__dirname, '../../../tests/fixtures/desktop_i18n_locked_copy.json'), 'utf8');
  const manifest = JSON.parse(source) as { entries: Array<{ id: string; expected: string }> };
  return new Map(manifest.entries.map((entry) => [entry.id, entry.expected]));
}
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

  it('says the database update outlasted the wait, keeping the address and Try again', () => {
    const ceiling = status({ phase: 'failed', notice: { code: 'database_migration_timeout' }, retryable: true });
    for (const catalog of [enCatalog, zhCatalog]) {
      const view = projectBootstrapCard(ceiling, catalog, { slow: true });
      expect(view.message).toBe(catalog.notices.database_migration_timeout);
      expect(view.showHint).toBe(false);
      expect(view.origin).toBe(LOOPBACK_ORIGIN);
      expect(view.showRetry).toBe(true);
      expect(view.showHelp).toBe(false);
      expect(view.showTrack).toBe(false);

      // The ordinary timeout keeps its own sentence.
      const timeout = projectBootstrapCard(
        status({ phase: 'failed', notice: { code: 'ready_timeout', seconds: 120 }, retryable: true }),
        catalog,
      );
      expect(timeout.message).toBe(catalog.notices.ready_timeout.replace('{{seconds}}', '120'));
      expect(timeout.origin).toBe(LOOPBACK_ORIGIN);
      expect(timeout.showRetry).toBe(true);
    }
    expect(enCatalog.notices.database_migration_timeout).toBe(
      'The database update has taken more than 30 minutes. Choose Try again to keep waiting.',
    );
    expect(zhCatalog.notices.database_migration_timeout).toBe('数据库更新超过 30 分钟还没有完成。点「重试」可以继续等。');
    expect(enCatalog.notices.ready_timeout).toBe('The Avibe Runtime did not become ready within {{seconds}} seconds.');
    expect(zhCatalog.notices.ready_timeout).toBe('Avibe Runtime 未能在 {{seconds}} 秒内就绪。');
  });

  it('says the database is being updated in place of the slow-start line', () => {
    const migrating = status({ phase: 'starting', notice: { code: 'database_migrating' } });
    for (const catalog of [enCatalog, zhCatalog]) {
      const early = projectBootstrapCard(migrating, catalog);
      expect(early.message).toBe(catalog.notices.starting);
      expect(early.showHint).toBe(false);
      expect(early.origin).toBeNull();
      expect(early.showTrack).toBe(true);
      expect(early.showActions).toBe(false);

      const late = projectBootstrapCard(migrating, catalog, { slow: true });
      expect(late.message).toBe(catalog.notices.starting);
      expect(late.hint).toBe(catalog.notices.database_migrating);
      expect(late.showHint).toBe(true);
      expect(late.origin).toBeNull();
      expect(late.documentTitle).toBe('Avibe');

      // The ordinary start keeps its own line.
      expect(projectBootstrapCard(status({}), catalog, { slow: true }).hint).toBe(catalog.slowStart);
    }
    expect(enCatalog.notices.database_migrating).toBe(
      'Updating the database. This can take a few minutes. Please keep Avibe open.',
    );
    expect(zhCatalog.notices.database_migrating).toBe('正在更新数据库，可能需要几分钟。请先不要关闭 Avibe。');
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
      messageParts: [{ kind: 'text', text: zhCatalog.shellUnavailable }],
      hint: null,
      hintParts: [],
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

describe('selectLocale and notice fallbacks', () => {
  it('selects zh or en from navigator languages with en fallback', () => {
    expect(selectLocale(['zh-CN', 'en-US'])).toBe('zh');
    expect(selectLocale(['en-GB', 'zh-Hans'])).toBe('en');
    expect(selectLocale(['fr-FR'])).toBe('en');
  });

  it('falls back to genericFailure for unknown notice codes or invalid timeout seconds', () => {
    const projectMessage = (notice: BootstrapStatus['notice']) =>
      projectBootstrapCard(status({ phase: 'failed', notice, retryable: true }), enCatalog).message;
    expect(projectMessage({ code: 'unknown_code' })).toBe(enCatalog.genericFailure);
    expect(projectMessage({ code: 'ready_timeout' })).toBe(enCatalog.genericFailure);
    expect(projectMessage({ code: 'ready_timeout', seconds: -1 })).toBe(enCatalog.genericFailure);
    expect(projectMessage({ code: 'ready_timeout', seconds: 45 })).toBe(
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

  it('renders device start refusals in three parts (do, why, mono detail) with fallbacks and safe mailto links', () => {
    expect(DEFAULT_SUPPORT_EMAIL).toBe(SUPPORT_EMAIL);

    const a1NoProcEn = enCatalog.notices.partial_cut_waiting_for_recovery;
    const a1NoProcZh = zhCatalog.notices.partial_cut_waiting_for_recovery;

    // A1 with invalid/unreadable label falls back to A1 without process (keeps loopback origin).
    const unreadable = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: { code: 'partial_cut_waiting_for_process', pid: 4821, label: 'process command unreadable' },
        retryable: true,
      }),
      enCatalog,
    );
    expect(unreadable.message).toBe(a1NoProcEn.do);
    expect(unreadable.hint).toBe(a1NoProcEn.why);
    expect(unreadable.showHint).toBe(true);
    expect(unreadable.origin).toBe(LOOPBACK_ORIGIN);

    const invalidPidZh = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: { code: 'partial_cut_waiting_for_process', pid: 0, label: 'python main.py' },
        retryable: true,
      }),
      zhCatalog,
    );
    expect(invalidPidZh.message).toBe(a1NoProcZh.do);
    expect(invalidPidZh.hint).toBe(a1NoProcZh.why);
    expect(invalidPidZh.origin).toBe(LOOPBACK_ORIGIN);

    // A1 with valid pid and closed-vocabulary label renders do/why + "{label} (PID {pid})" on the mono line.
    const a1Process = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: { code: 'partial_cut_waiting_for_process', pid: 4821, label: 'python main.py' },
        retryable: true,
      }),
      enCatalog,
    );
    expect(a1Process.message).toBe(
      'Quit the program below and choose Try again, or restart this computer and open Avibe again.',
    );
    expect(a1Process.hint).toBe("The last update didn't finish, and Avibe is waiting for that program to exit.");
    expect(a1Process.showHint).toBe(true);
    expect(a1Process.origin).toBe('python main.py (PID 4821)');

    // A2/A3/A4 with missing or control-char path fall back to genericFailure (no hint, loopback origin).
    for (const code of ['registry_link_target_missing', 'registry_unreadable', 'registry_recovery_files_present']) {
      const missing = projectBootstrapCard(
        status({ phase: 'failed', origin: LOOPBACK_ORIGIN, notice: { code }, retryable: true }),
        enCatalog,
      );
      expect(missing.message).toBe(enCatalog.genericFailure);
      expect(missing.showHint).toBe(false);
      expect(missing.origin).toBe(LOOPBACK_ORIGIN);

      for (const badPath of ['/tmp/bad\npath', '/Users/a\u202eb/vibe.sqlite', '/Users/a\u2066b/vibe.sqlite']) {
        const bad = projectBootstrapCard(
          status({ phase: 'failed', origin: LOOPBACK_ORIGIN, notice: { code, path: badPath }, retryable: true }),
          enCatalog,
        );
        expect(bad.message).toBe(enCatalog.genericFailure);
        expect(bad.showHint).toBe(false);
        expect(bad.origin).toBe(LOOPBACK_ORIGIN);
      }
    }

    // A4 renders do (with a single mailto link, no CLI command) in #message, why in #hint, and hostile path verbatim on #origin.
    const host = document.createElement('div');
    const card = mountBootstrapCard(host, '/logo.png');
    const hostilePath = '/Users/<mail>{{support}}</mail>/$&$1/vibe.sqlite';
    for (const catalog of [enCatalog, zhCatalog]) {
      applyBootstrapCardView(
        card,
        projectBootstrapCard(
          status({
            phase: 'failed',
            origin: LOOPBACK_ORIGIN,
            notice: { code: 'registry_recovery_files_present', path: hostilePath },
            retryable: true,
          }),
          catalog,
          { supportEmail: SUPPORT_EMAIL },
        ),
        catalog,
      );
      const links = card.messageEl.querySelectorAll('a.desktop-bootstrap__mail');
      expect(links).toHaveLength(1);
      expect(links[0]?.getAttribute('href')).toBe(`mailto:${SUPPORT_EMAIL}`);
      expect(links[0]?.textContent).toBe(SUPPORT_EMAIL);
      expect(card.messageEl.querySelectorAll('span.desktop-bootstrap__command')).toHaveLength(0);
      expect(card.messageEl.textContent).not.toContain('vibe status');
      expect(card.hintEl.hidden).toBe(false);
      expect(card.hintEl.querySelectorAll('a')).toHaveLength(0);
      expect(card.hintEl.querySelectorAll('span.desktop-bootstrap__command')).toHaveLength(0);
      expect(card.hintEl.textContent).not.toContain('vibe status');
      expect(card.originRowEl.hidden).toBe(false);
      expect(card.originEl.textContent).toBe(hostilePath);
      expect(card.originEl.querySelectorAll('a')).toHaveLength(0);
    }

    // Inline commands (`vibe status` in A6, A7, device_recovery_failed) sit inside a nowrap element with an ordinary ASCII space.
    for (const catalog of [zhCatalog, enCatalog]) {
      for (const notice of [
        { code: 'registry_phase_unknown' },
        { code: 'partial_cut_record_conflict' },
        { code: 'device_recovery_failed' },
      ]) {
        applyBootstrapCardView(
          card,
          projectBootstrapCard(
            status({ phase: 'failed', origin: LOOPBACK_ORIGIN, notice, retryable: true }),
            catalog,
            { supportEmail: SUPPORT_EMAIL },
          ),
          catalog,
        );
        const commands = card.hintEl.querySelectorAll('span.desktop-bootstrap__command');
        expect(commands).toHaveLength(1);
        expect(commands[0]?.textContent).toBe('vibe status');
        expect(commands[0]?.textContent?.includes(' ')).toBe(true);
        expect(commands[0]?.textContent?.includes('\u00a0')).toBe(false);
        expect(card.hintEl.textContent?.includes('\u00a0')).toBe(false);
        const supportLinks = card.hintEl.querySelectorAll('a.desktop-bootstrap__mail');
        expect(supportLinks).toHaveLength(1);
        expect(supportLinks[0]?.getAttribute('href')).toBe(`mailto:${SUPPORT_EMAIL}`);
      }

      // device_recovery_busy renders DO/WHY cleanly, ignores spurious detail fields, and keeps the loopback origin.
      const busyView = projectBootstrapCard(
        status({
          phase: 'failed',
          origin: LOOPBACK_ORIGIN,
          notice: {
            code: 'device_recovery_busy',
            pid: 4821,
            label: 'python main.py',
            path: '/Users/alex/.avibe/state/vibe.sqlite',
          },
          retryable: true,
        }),
        catalog,
        { supportEmail: SUPPORT_EMAIL },
      );
      expect(busyView.message).toBe(catalog.notices.device_recovery_busy.do);
      expect(busyView.hint).toBe(catalog.notices.device_recovery_busy.why);
      expect(busyView.showHint).toBe(true);
      expect(busyView.origin).toBe(LOOPBACK_ORIGIN);
      applyBootstrapCardView(card, busyView, catalog);
      expect(card.hintEl.querySelectorAll('a')).toHaveLength(0);
      expect(card.hintEl.querySelectorAll('span.desktop-bootstrap__command')).toHaveLength(0);
    }
  });

  it('renders insufficient_disk_space in three parts with rounded decimal GB, nothing_changed gating, and safe path display', () => {
    const samplePath = '/Volumes/Data/Avibe/state';
    const host = document.createElement('div');
    const card = mountBootstrapCard(host, '/logo.png');

    // Present with nothing_changed: true (verbatim EN and ZH)
    const enUnchanged = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: {
          code: 'insufficient_disk_space',
          need_bytes: 2_100_000_001,
          path: samplePath,
          nothing_changed: true,
        },
        retryable: true,
      }),
      enCatalog,
    );
    expect(enUnchanged).toMatchObject({
      phase: 'failed',
      message: 'Free at least 2.2 GB on the disk that holds the location below, then choose Try again.',
      hint: "This update needs room for the database first, and there isn't enough. Avibe didn't start and nothing was changed.",
      showHint: true,
      showTrack: false,
      origin: samplePath,
      showRetry: true,
      showHelp: false,
      showActions: true,
      documentTitle: enCatalog.notRunningTitle,
    });
    applyBootstrapCardView(card, enUnchanged, enCatalog);
    expect(card.messageEl.textContent).toBe(enUnchanged.message);
    const enAmounts = card.messageEl.querySelectorAll('span.desktop-bootstrap__nowrap');
    expect(enAmounts).toHaveLength(1);
    expect(enAmounts[0]?.textContent).toBe('2.2 GB');
    expect(card.messageEl.textContent?.includes('\u00a0')).toBe(false);
    expect(card.hintEl.hidden).toBe(false);
    expect(card.hintEl.textContent).toBe(enUnchanged.hint);
    expect(card.originRowEl.hidden).toBe(false);
    expect(card.originEl.textContent).toBe(samplePath);
    expect(card.retryEl.hidden).toBe(false);
    expect(card.helpEl.hidden).toBe(true);

    const zhUnchanged = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: {
          code: 'insufficient_disk_space',
          need_bytes: 2_100_000_001,
          path: samplePath,
          nothing_changed: true,
        },
        retryable: true,
      }),
      zhCatalog,
    );
    expect(zhUnchanged).toMatchObject({
      phase: 'failed',
      message: '请在下面这个位置所在的磁盘上腾出至少 2.2 GB，然后点「重试」。',
      hint: '这次更新需要先给数据库留出空间，现在不够。Avibe 没有启动，也没有改动任何东西。',
      showHint: true,
      origin: samplePath,
      showRetry: true,
      showHelp: false,
    });

    // Present with nothing_changed: false (or omitted): drop "nothing was changed" clause
    for (const nothingChanged of [false, undefined] as const) {
      const enAfterRecovery = projectBootstrapCard(
        status({
          phase: 'failed',
          origin: LOOPBACK_ORIGIN,
          notice: {
            code: 'insufficient_disk_space',
            need_bytes: 2_100_000_001,
            path: samplePath,
            ...(nothingChanged !== undefined ? { nothing_changed: nothingChanged } : {}),
          },
          retryable: true,
        }),
        enCatalog,
      );
      expect(enAfterRecovery.message).toBe(
        'Free at least 2.2 GB on the disk that holds the location below, then choose Try again.',
      );
      expect(enAfterRecovery.hint).toBe(
        "This update needs room for the database first, and there isn't enough. Avibe didn't start.",
      );
      expect(enAfterRecovery.origin).toBe(samplePath);

      const zhAfterRecovery = projectBootstrapCard(
        status({
          phase: 'failed',
          origin: LOOPBACK_ORIGIN,
          notice: {
            code: 'insufficient_disk_space',
            need_bytes: 2_100_000_001,
            path: samplePath,
            ...(nothingChanged !== undefined ? { nothing_changed: nothingChanged } : {}),
          },
          retryable: true,
        }),
        zhCatalog,
      );
      expect(zhAfterRecovery.message).toBe('请在下面这个位置所在的磁盘上腾出至少 2.2 GB，然后点「重试」。');
      expect(zhAfterRecovery.hint).toBe('这次更新需要先给数据库留出空间，现在不够。Avibe 没有启动。');
      expect(zhAfterRecovery.origin).toBe(samplePath);
    }

    // Decimal GB rounded up to one decimal: ceil(need_bytes / 100_000_000) / 10
    const roundingCases: ReadonlyArray<readonly [number, string]> = [
      [2_100_000_001, '2.2 GB'],
      [2_100_000_000, '2.1 GB'],
      [1_000_000_000, '1.0 GB'],
      [100_000_001, '0.2 GB'],
      [100_000_000, '0.1 GB'],
      [1, '0.1 GB'],
    ];
    for (const [needBytes, expectedGb] of roundingCases) {
      const view = projectBootstrapCard(
        status({
          phase: 'failed',
          origin: LOOPBACK_ORIGIN,
          notice: {
            code: 'insufficient_disk_space',
            need_bytes: needBytes,
            path: samplePath,
            nothing_changed: true,
          },
          retryable: true,
        }),
        enCatalog,
      );
      expect(view.message).toBe(
        `Free at least ${expectedGb} on the disk that holds the location below, then choose Try again.`,
      );
    }

    // Invalid need_bytes or invalid/missing path falls back to genericFailure
    const invalidNotices: BootstrapStatus['notice'][] = [
      { code: 'insufficient_disk_space', path: samplePath, nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: 0, path: samplePath, nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: -100, path: samplePath, nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: 1.5, path: samplePath, nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: Number.NaN, path: samplePath, nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: 2_100_000_001, nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: 2_100_000_001, path: '', nothing_changed: true },
      { code: 'insufficient_disk_space', need_bytes: 2_100_000_001, path: '/tmp/bad\npath', nothing_changed: true },
      {
        code: 'insufficient_disk_space',
        need_bytes: 2_100_000_001,
        path: '/Volumes/a\u202eb/state',
        nothing_changed: true,
      },
    ];
    for (const notice of invalidNotices) {
      const invalid = projectBootstrapCard(
        status({ phase: 'failed', origin: LOOPBACK_ORIGIN, notice, retryable: true }),
        enCatalog,
      );
      expect(invalid.message).toBe(enCatalog.genericFailure);
      expect(invalid.showHint).toBe(false);
      expect(invalid.origin).toBe(LOOPBACK_ORIGIN);
    }

    // Hostile path renders verbatim as plain text on #origin
    const hostilePath = '/Volumes/<mail>{{support}}</mail>/$&$1/state';
    applyBootstrapCardView(
      card,
      projectBootstrapCard(
        status({
          phase: 'failed',
          origin: LOOPBACK_ORIGIN,
          notice: {
            code: 'insufficient_disk_space',
            need_bytes: 2_100_000_001,
            path: hostilePath,
            nothing_changed: true,
          },
          retryable: true,
        }),
        enCatalog,
      ),
      enCatalog,
    );
    expect(card.originEl.textContent).toBe(hostilePath);
    expect(card.originEl.querySelectorAll('a')).toHaveLength(0);
  });

  it('keeps older host notices and absent insufficient_disk_space behavior unchanged', () => {
    const legacyRuntimeNotReady = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: { code: 'runtime_not_ready' },
        retryable: true,
      }),
      enCatalog,
    );
    expect(legacyRuntimeNotReady).toEqual({
      phase: 'failed',
      message: enCatalog.genericFailure,
      messageParts: [{ kind: 'text', text: enCatalog.genericFailure }],
      hint: null,
      hintParts: [],
      showHint: false,
      showTrack: false,
      origin: LOOPBACK_ORIGIN,
      showRetry: true,
      showHelp: false,
      showActions: true,
      documentTitle: enCatalog.notRunningTitle,
    });

    const discoveryFailed = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: '',
        notice: { code: 'runtime_discovery_failed' },
        retryable: true,
      }),
      enCatalog,
    );
    expect(discoveryFailed).toEqual({
      phase: 'failed',
      message: enCatalog.notices.runtime_discovery_failed,
      messageParts: [{ kind: 'text', text: enCatalog.notices.runtime_discovery_failed }],
      hint: null,
      hintParts: [],
      showHint: false,
      showTrack: false,
      origin: null,
      showRetry: true,
      showHelp: true,
      showActions: true,
      documentTitle: enCatalog.notRunningTitle,
    });

    const diskFullLegacy = projectBootstrapCard(
      status({
        phase: 'failed',
        origin: LOOPBACK_ORIGIN,
        notice: { code: 'database_disk_full' },
        retryable: true,
      }),
      zhCatalog,
    );
    expect(diskFullLegacy).toEqual({
      phase: 'failed',
      message: zhCatalog.notices.database_disk_full,
      messageParts: [{ kind: 'text', text: zhCatalog.notices.database_disk_full }],
      hint: null,
      hintParts: [],
      showHint: false,
      showTrack: false,
      origin: LOOPBACK_ORIGIN,
      showRetry: true,
      showHelp: false,
      showActions: true,
      documentTitle: zhCatalog.notRunningTitle,
    });
  });

  it('suppresses the slow-start hint during external_reconnect probing while keeping it for migrations and ordinary starts', () => {
    for (const catalog of [enCatalog, zhCatalog]) {
      const reconnecting = projectBootstrapCard(
        status({ phase: 'probing', notice: { code: 'probing', external_reconnect: true } }),
        catalog,
        { slow: true },
      );
      expect(reconnecting.message).toBe(catalog.notices.probing);
      expect(reconnecting.showHint).toBe(false);
      expect(reconnecting.hint).toBeNull();
      expect(reconnecting.showTrack).toBe(true);

      const preparingExternal = projectBootstrapCard(
        status({ phase: 'probing', origin: '', notice: { code: 'preparing', external_reconnect: true } }),
        catalog,
        { slow: true },
      );
      expect(preparingExternal.showHint).toBe(false);
      expect(preparingExternal.hint).toBeNull();

      // Database migration hint still appears when migrating.
      const migrating = projectBootstrapCard(
        status({ phase: 'starting', notice: { code: 'database_migrating' } }),
        catalog,
        { slow: true },
      );
      expect(migrating.showHint).toBe(true);
      expect(migrating.hint).toBe(catalog.notices.database_migrating);
    }
  });

  it('renders external_service_unavailable in zh and en with the Try again button and unbroken vibe start', () => {
    const locked = loadLockedCopy();
    const unavailable = status({
      phase: 'failed',
      origin: LOOPBACK_ORIGIN,
      notice: { code: 'external_service_unavailable' },
      retryable: true,
    });

    const zhExpected = locked.get('bootstrap.external_service_unavailable.zh');
    const enExpected = locked.get('bootstrap.external_service_unavailable.en');
    expect(zhExpected).toBeTruthy();
    expect(enExpected).toBeTruthy();
    expect(zhCatalog.notices.external_service_unavailable).toBe(zhExpected);
    expect(enCatalog.notices.external_service_unavailable).toBe(enExpected);

    for (const [catalog, expected] of [
      [zhCatalog, zhExpected as string],
      [enCatalog, enExpected as string],
    ] as const) {
      const view = projectBootstrapCard(unavailable, catalog, { slow: true });
      expect(view.phase).toBe('failed');
      expect(view.message).toBe(expected);
      expect(view.messageParts.some((part) => part.kind === 'command' && part.text === 'vibe start')).toBe(true);
      expect(view.hint).toBeNull();
      expect(view.showHint).toBe(false);
      expect(view.showTrack).toBe(false);
      expect(view.origin).toBe(LOOPBACK_ORIGIN);
      expect(view.showRetry).toBe(true);
      expect(view.showHelp).toBe(false);
      expect(view.showActions).toBe(true);
      expect(view.documentTitle).toBe(catalog.notRunningTitle);

      const container = document.createElement('div');
      const card = mountBootstrapCard(container, '/logo.png');
      applyBootstrapCardView(card, view, catalog);
      expect(card.messageEl.textContent).toBe(expected);
      expect(card.messageEl.querySelector('.desktop-bootstrap__command')?.textContent).toBe('vibe start');
      expect(card.retryEl.hidden).toBe(false);
      expect(card.retryEl.textContent).toBe(catalog.retry);
      expect(card.helpEl.hidden).toBe(true);
      expect(card.originEl.textContent).toBe(LOOPBACK_ORIGIN);
    }
  });

  it('renders takeover progress and unrecovered cards with locked zh copy and immediate keepOpen hint', () => {
    const locked = loadLockedCopy();

    const runningCodes = [
      'takeover_stopping',
      'takeover_starting',
      'takeover_updating_cli',
      'takeover_rolling_back',
      'takeover_recovering',
    ] as const;

    for (const code of runningCodes) {
      const zhView = projectBootstrapCard(
        status({ phase: 'starting', origin: '', attempt: 0, notice: { code }, retryable: false }),
        zhCatalog,
        { slow: false },
      );
      expect(zhView.message).toBe(locked.get(`bootstrap.${code}.zh`));
      expect(zhView.hint).toBe(locked.get('bootstrap.takeoverKeepOpen.zh'));
      expect(zhView.showHint).toBe(true);
      expect(zhView.showTrack).toBe(true);
      expect(zhView.origin).toBeNull();
      expect(zhView.showActions).toBe(false);

      const enView = projectBootstrapCard(
        status({ phase: 'starting', origin: '', attempt: 0, notice: { code }, retryable: false }),
        enCatalog,
        { slow: false },
      );
      expect(enView.message).toBe(enCatalog.notices[code]);
      expect(enView.hint).toBe(enCatalog.takeoverKeepOpen);
      expect(enView.showHint).toBe(true);
      expect(enView.showTrack).toBe(true);
      expect(enView.origin).toBeNull();
    }

    const zhCli = projectBootstrapCard(
      status({ phase: 'failed', origin: '', attempt: 0, notice: { code: 'takeover_unrecovered_cli' }, retryable: true }),
      zhCatalog,
    );
    expect(zhCli.message).toBe(locked.get('bootstrap.takeover_unrecovered_cli.do.zh'));
    expect(zhCli.hint).toBe(locked.get('bootstrap.takeover_unrecovered_cli.why.zh'));
    expect(zhCli.messageParts.some((part) => part.kind === 'command' && part.text === 'vibe start')).toBe(true);
    expect(zhCli.hintParts).toEqual([
      { kind: 'nowrap', text: '上次切换没有完成，也没能自动恢复。' },
      { kind: 'nowrap', text: '数据和会话都还在。' },
    ]);
    expect(zhCli.showTrack).toBe(false);
    expect(zhCli.showRetry).toBe(true);
    expect(zhCli.showHelp).toBe(false);
    expect(zhCli.origin).toBeNull();

    const zhDesktop = projectBootstrapCard(
      status({ phase: 'failed', origin: '', attempt: 0, notice: { code: 'takeover_unrecovered_desktop' }, retryable: false }),
      zhCatalog,
    );
    expect(zhDesktop.message).toBe(locked.get('bootstrap.takeover_unrecovered_desktop.do.zh'));
    expect(zhDesktop.hint).toBe(locked.get('bootstrap.takeover_unrecovered_desktop.why.zh'));
    expect(zhDesktop.showTrack).toBe(false);
    expect(zhDesktop.showRetry).toBe(false);
    expect(zhDesktop.showActions).toBe(false);
    expect(zhDesktop.origin).toBeNull();

    const zhReinstall = projectBootstrapCard(
      status({ phase: 'failed', origin: '', attempt: 0, notice: { code: 'takeover_unrecovered_reinstall' }, retryable: true }),
      zhCatalog,
    );
    expect(zhReinstall.message).toBe(locked.get('bootstrap.takeover_unrecovered_reinstall.do.zh'));
    expect(zhReinstall.hint).toBe(locked.get('bootstrap.takeover_unrecovered_reinstall.why.zh'));
    expect(zhReinstall.showTrack).toBe(false);
    expect(zhReinstall.showRetry).toBe(true);
    expect(zhReinstall.origin).toBe(INSTALL_SCRIPT_COMMAND);

    const container = document.createElement('div');
    const card = mountBootstrapCard(container, '/logo.png');
    applyBootstrapCardView(card, zhCli, zhCatalog);
    expect(card.messageEl.querySelector('.desktop-bootstrap__command')?.textContent).toBe('vibe start');
    expect(card.hintEl.querySelectorAll('.desktop-bootstrap__nowrap')).toHaveLength(2);
    expect(card.retryEl.hidden).toBe(false);
    expect(card.originRowEl.hidden).toBe(true);

    applyBootstrapCardView(card, zhReinstall, zhCatalog);
    expect(card.originRowEl.hidden).toBe(false);
    expect(card.originEl.textContent).toBe(INSTALL_SCRIPT_COMMAND);
    expect(card.retryEl.hidden).toBe(false);

    applyBootstrapCardView(card, zhDesktop, zhCatalog);
    expect(card.retryEl.hidden).toBe(true);
    expect(card.actionsEl.hidden).toBe(true);
    expect(card.originRowEl.hidden).toBe(true);
  });

  it('selects desktop platform from navigator userAgentData, platform, and userAgent without misclassifying Darwin', () => {
    expect(selectBootstrapPlatform({
      userAgentData: { platform: 'Windows' },
      platform: 'Win32',
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Edg/131.0.0.0',
    })).toBe('windows');
    // Missing userAgentData falls back to platform, then userAgent.
    expect(selectBootstrapPlatform({ platform: 'Win32' })).toBe('windows');
    expect(selectBootstrapPlatform({ userAgentData: { platform: '' }, platform: 'Win32' })).toBe('windows');
    expect(selectBootstrapPlatform({
      platform: '',
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0',
    })).toBe('windows');

    expect(selectBootstrapPlatform({ platform: 'MacIntel' })).toBe('macos');
    expect(selectBootstrapPlatform({ userAgentData: { platform: 'macOS' }, platform: 'MacIntel' })).toBe('macos');
    expect(selectBootstrapPlatform({ platform: 'Darwin' })).toBe('macos');
    expect(selectBootstrapPlatform({
      platform: '',
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
    })).toBe('macos');

    expect(selectBootstrapPlatform({ platform: 'Linux x86_64' })).toBe('linux');
    expect(selectBootstrapPlatform({ userAgentData: { platform: 'Linux' }, platform: 'Linux aarch64' })).toBe('linux');
    expect(selectBootstrapPlatform({
      platform: '',
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/605.1.15',
    })).toBe('linux');

    // Unknown or absent navigator returns undefined, defaulting to Mac/Linux copy and bash command.
    expect(selectBootstrapPlatform(undefined)).toBeUndefined();
    expect(selectBootstrapPlatform({})).toBeUndefined();
    expect(installScriptCommand(undefined)).toBe(INSTALL_SCRIPT_COMMAND);
    expect(installScriptCommand('macos')).toBe(INSTALL_SCRIPT_COMMAND);
    expect(installScriptCommand('linux')).toBe(INSTALL_SCRIPT_COMMAND);
    expect(installScriptCommand('windows')).toBe(WINDOWS_INSTALL_SCRIPT_COMMAND);
  });

  it('picks the canonical install command and platform-specific takeover copy for macOS, Linux, Windows, and unknown', () => {
    const locked = loadLockedCopy();
    const reinstallStatus = status({
      phase: 'failed',
      origin: '',
      attempt: 0,
      notice: { code: 'takeover_unrecovered_reinstall' },
      retryable: true,
    });
    const desktopStatus = status({
      phase: 'failed',
      origin: '',
      attempt: 0,
      notice: { code: 'takeover_unrecovered_desktop' },
      retryable: false,
    });

    const cases: Array<{
      platform: BootstrapPlatform | undefined;
      expectOrigin: string;
      reinstallDoKey: string;
      desktopDoKey: string;
    }> = [
      {
        platform: 'macos',
        expectOrigin: INSTALL_SCRIPT_COMMAND,
        reinstallDoKey: 'bootstrap.takeover_unrecovered_reinstall.do',
        desktopDoKey: 'bootstrap.takeover_unrecovered_desktop.do',
      },
      {
        platform: 'linux',
        expectOrigin: INSTALL_SCRIPT_COMMAND,
        reinstallDoKey: 'bootstrap.takeover_unrecovered_reinstall.do',
        desktopDoKey: 'bootstrap.takeover_unrecovered_desktop.do',
      },
      {
        platform: undefined,
        expectOrigin: INSTALL_SCRIPT_COMMAND,
        reinstallDoKey: 'bootstrap.takeover_unrecovered_reinstall.do',
        desktopDoKey: 'bootstrap.takeover_unrecovered_desktop.do',
      },
      {
        platform: 'windows',
        expectOrigin: WINDOWS_INSTALL_SCRIPT_COMMAND,
        reinstallDoKey: 'bootstrap.takeover_unrecovered_reinstall.doWindows',
        desktopDoKey: 'bootstrap.takeover_unrecovered_desktop.doWindows',
      },
    ];

    for (const item of cases) {
      for (const [locale, catalog] of [['en', enCatalog], ['zh', zhCatalog]] as const) {
        const reinstallView = projectBootstrapCard(reinstallStatus, catalog, { platform: item.platform });
        expect(reinstallView.message).toBe(locked.get(`${item.reinstallDoKey}.${locale}`));
        expect(reinstallView.hint).toBe(locked.get(`bootstrap.takeover_unrecovered_reinstall.why.${locale}`));
        expect(reinstallView.origin).toBe(item.expectOrigin);
        expect(reinstallView.messageParts.some((part) => part.kind === 'command' && part.text === 'vibe start')).toBe(true);

        const desktopView = projectBootstrapCard(desktopStatus, catalog, { platform: item.platform });
        expect(desktopView.message).toBe(locked.get(`${item.desktopDoKey}.${locale}`));
        expect(desktopView.hint).toBe(locked.get(`bootstrap.takeover_unrecovered_desktop.why.${locale}`));
        expect(desktopView.origin).toBeNull();
        expect(desktopView.showRetry).toBe(false);
      }
    }

    // Windows reinstall card uses PowerShell (never Terminal / bash / curl) and renders the PS1 command in DOM.
    const winEn = projectBootstrapCard(reinstallStatus, enCatalog, { platform: 'windows' });
    const winZh = projectBootstrapCard(reinstallStatus, zhCatalog, { platform: 'windows' });
    expect(winEn.message).toContain('PowerShell');
    expect(winEn.message.toLowerCase()).not.toContain('terminal');
    expect(winZh.message).toContain('PowerShell');
    expect(winZh.message).not.toContain('终端');

    const container = document.createElement('div');
    const card = mountBootstrapCard(container, '/logo.png');
    applyBootstrapCardView(card, winEn, enCatalog);
    expect(card.originRowEl.hidden).toBe(false);
    expect(card.originEl.textContent).toBe(WINDOWS_INSTALL_SCRIPT_COMMAND);
    expect(card.messageEl.querySelector('.desktop-bootstrap__command')?.textContent).toBe('vibe start');
  });

  it('never mentions bash or curl on any bootstrap card when running on Windows', () => {
    const sampleNoticeFor = (code: string) => {
      if (code === 'ready_timeout') return { code, seconds: 120 };
      if (code === 'partial_cut_waiting_for_process') {
        return { code, pid: 4242, label: 'python main.py' };
      }
      if (code === 'insufficient_disk_space') {
        return { code, need_bytes: 2_100_000_001, path: 'C:\\Users\\Alice\\.avibe\\state', nothing_changed: true };
      }
      if (
        code === 'interrupted_first_start'
        || code === 'registry_link_target_missing'
        || code === 'registry_unreadable'
        || code === 'registry_recovery_files_present'
      ) {
        return { code, path: 'C:\\Users\\Alice\\.avibe\\state\\vibe.sqlite' };
      }
      return { code };
    };

    for (const catalog of [enCatalog, zhCatalog]) {
      const views = [
        projectBootstrapCard(null, catalog, { platform: 'windows', slow: true }),
        projectBootstrapCard(null, catalog, { platform: 'windows', unavailable: true }),
        projectBootstrapCard(
          status({
            phase: 'failed',
            origin: '',
            notice: {
              code: 'insufficient_disk_space',
              need_bytes: 500_000_000,
              path: 'C:\\Users\\Alice\\.avibe\\state',
              nothing_changed: false,
            },
            retryable: true,
          }),
          catalog,
          { platform: 'windows' },
        ),
        ...[...NOTICE_CODES].map((code) =>
          projectBootstrapCard(
            status({
              phase: code === 'ready' ? 'ready' : code === 'starting' || code === 'probing' ? code : 'failed',
              origin: LOOPBACK_ORIGIN,
              notice: sampleNoticeFor(code),
              retryable: true,
            }),
            catalog,
            { platform: 'windows', slow: true },
          ),
        ),
      ];

      for (const view of views) {
        const rendered = [
          view.message,
          view.hint ?? '',
          view.origin ?? '',
          view.documentTitle,
          ...view.messageParts.map((part) => (part.kind === 'mail' ? part.email : part.text)),
          ...view.hintParts.map((part) => (part.kind === 'mail' ? part.email : part.text)),
        ].join('\n');
        expect(rendered).not.toMatch(/\bbash\b|\bcurl\b/i);
      }
    }
  });

  it('renders interrupted_first_start in zh and en with the file path in the selectable mono row', () => {
    for (const [locale, catalog, expectedMessage] of [
      [
        'en',
        enCatalog,
        'The first start was cut off. The database is still empty, so nothing is lost. Move this file somewhere else, then start Avibe again:',
      ],
      [
        'zh',
        zhCatalog,
        '第一次启动中途断了，数据库还是空的，没有丢东西。把这个文件移到别处，再启动一次：',
      ],
    ] as const) {
      for (const dbPath of [
        '/Users/alex/.avibe/state/vibe.sqlite',
        'C:\\Users\\alex\\.avibe\\state\\vibe.sqlite',
      ]) {
        const view = projectBootstrapCard(
          status({
            phase: 'failed',
            origin: LOOPBACK_ORIGIN,
            notice: { code: 'interrupted_first_start', path: dbPath },
            retryable: true,
          }),
          catalog,
        );
        expect(view.message, `${locale} message`).toBe(expectedMessage);
        expect(view.hint).toBeNull();
        expect(view.origin).toBe(dbPath);
        expect(view.showRetry).toBe(true);

        const container = document.createElement('div');
        const card = mountBootstrapCard(container, '/logo.png');
        applyBootstrapCardView(card, view, catalog);
        expect(card.messageEl.textContent).toBe(expectedMessage);
        expect(card.hintEl.hidden).toBe(true);
        expect(card.originRowEl.hidden).toBe(false);
        expect(card.originEl.tagName).toBe('CODE');
        expect(card.originEl.textContent).toBe(dbPath);
      }
    }
  });
});
