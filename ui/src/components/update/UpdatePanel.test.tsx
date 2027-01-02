// @vitest-environment jsdom
// ui/design: update/instance-and-app. The owner updated this computer's desktop app while meaning to update
// the instance it showed: one panel, one "Update", nothing saying whose. With two subjects in the panel,
// each version, state and button must say whose it is.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import { UpdatePanel, UpdateSubjectsPanel, type UpdateSubjectSection } from './UpdatePanel';
import { modelFromDesktopRelay, modelFromDesktopState, modelFromRuntime, withProgramLayer } from './updatePanelModel';
import type { ProgramLayerStatus, UpdateSnapshot } from './types';
// Copied from tests/fixtures/windows_pip_self_update.json on backend PR #4894.
import windowsPipFixture from './__fixtures__/windows_pip_self_update.json';

const i18n = createInstance();
await i18n.init({ lng: 'en', resources: { en: { translation: en }, zh: { translation: zh } } });
afterEach(cleanup);

const CHECKED = '2026-11-20T07:00:00Z';
const idle = { checking: false, installing: false, restarting: false, result: null, prereleases: true, autoUpdate: false, checkedAt: CHECKED };
const instance = (extra = {}, view = {}) => modelFromRuntime(
  { current: '3.2.8rc2', latest: '3.2.8rc4', has_update: true, error: null, ...extra }, { ...idle, ...view },
);
const app = (phase: 'available' | 'current') => modelFromDesktopState({
  phase, latest: phase === 'available' ? '3.2.8-rc.4' : null, channel: 'test', prereleases: true, skippedVersion: null,
  interactive: true, autoUpdate: false, checkedAt: CHECKED, hostActions: ['check', 'prereleases', 'auto_update', 'install'],
}, { current: phase === 'available' ? '3.2.8-rc.2' : '3.2.8-rc.4' });

function mount(instanceSection: UpdateSubjectSection, appSection: UpdateSubjectSection) {
  render(<I18nextProvider i18n={i18n}>
    <UpdateSubjectsPanel instanceName="alex" instance={instanceSection} app={appSection} check={{ run: () => {} }} close={() => {}} />
  </I18nextProvider>);
  const section = (kind: string) => within(document.querySelector<HTMLElement>(`[data-update-subject="${kind}"]`)!);
  return { alex: section('instance'), thisApp: section('app') };
}

it('gives each subject its own named version and a button that says what it updates', () => {
  const updateInstance = vi.fn();
  const updateApp = vi.fn();
  const { alex, thisApp } = mount(
    { model: instance(), actions: { update: { run: updateInstance } } },
    { model: app('available'), actions: { update: { run: updateApp } } },
  );
  // The instance first, under its own name, with its version beside it; then this computer's app with its own.
  expect(document.querySelectorAll('[data-update-subject]')[0].getAttribute('data-update-subject')).toBe('instance');
  expect(alex.getByRole('button', { name: 'alex' })).toBeTruthy();
  expect(alex.getByText('3.2.8rc2')).toBeTruthy();
  expect(thisApp.getByRole('button', { name: en.update.subject.app })).toBeTruthy();
  // No bare "Current version", and no bare "Update": the two would be the same ambiguity again.
  expect(screen.queryByText(en.update.row.current)).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();
  // Each offer says what installing does to that subject.
  expect(alex.getByText(/alex restarts to finish/)).toBeTruthy();
  expect(thisApp.getByText(/Avibe on this computer restarts to finish\. alex is not affected\./)).toBeTruthy();

  fireEvent.click(alex.getByRole('button', { name: 'Update alex' }));
  expect(updateInstance).toHaveBeenCalledOnce();
  expect(updateApp).not.toHaveBeenCalled();
  fireEvent.click(thisApp.getByRole('button', { name: 'Update this app' }));
  expect(updateApp).toHaveBeenCalledOnce();
  expect(updateInstance).toHaveBeenCalledOnce();
});

it('names what was updated, and the other subject still says it is behind', () => {
  const { alex, thisApp } = mount(
    { model: instance({ current: '3.2.8rc4', has_update: false }, { result: { ok: true, target: '3.2.8rc4' } }), actions: { update: { run: () => {} } } },
    { model: app('available'), actions: { update: { run: () => {} } } },
  );
  expect(alex.getByText('alex updated to 3.2.8rc4')).toBeTruthy();
  expect(alex.queryByRole('button', { name: 'Update alex' })).toBeNull();
  expect(thisApp.getByText(en.update.status.available)).toBeTruthy();
  expect(thisApp.getByRole('button', { name: 'Update this app' })).toBeTruthy();
});

it("keeps a subject's last check and switches behind its name, and sends them to that subject only", () => {
  const instancePrereleases = vi.fn();
  const appPrereleases = vi.fn();
  const { alex, thisApp } = mount(
    { model: instance(), actions: { setPrereleases: instancePrereleases } },
    { model: app('current'), actions: { setPrereleases: appPrereleases } },
  );
  expect(screen.queryByRole('switch')).toBeNull();
  fireEvent.click(alex.getByRole('button', { name: 'alex' }));
  expect(alex.getByText(en.update.row.checkedAt)).toBeTruthy();
  fireEvent.click(alex.getByRole('switch', { name: en.update.setting.prereleases }));
  expect(instancePrereleases).toHaveBeenCalledExactlyOnceWith(false);
  expect(appPrereleases).not.toHaveBeenCalled();
  expect(thisApp.queryByRole('switch')).toBeNull();
});

it('shows an instance it cannot reach, or one the account cannot update, without a button', () => {
  const { alex } = mount({ model: null, actions: {} }, { model: app('current'), actions: {} });
  expect(alex.getByText(en.desktopClient.disconnected)).toBeTruthy();
  expect(alex.queryByRole('button', { name: /Update/ })).toBeNull();
  cleanup();
  // It answers, but no longer accepts the app's sign-in: not "disconnected".
  const refused = mount({ model: null, unavailable: 'unauthorized', actions: {} }, { model: app('current'), actions: {} });
  expect(refused.alex.queryByText(en.desktopClient.disconnected)).toBeNull();
  expect(refused.alex.getByText("Can't read alex's update status here.")).toBeTruthy();
  cleanup();
  // A member who cannot manage the instance: its container passes no install action.
  const member = mount({ model: instance(), actions: {} }, { model: app('current'), actions: {} });
  expect(member.alex.getByText(en.update.status.available)).toBeTruthy();
  expect(member.alex.queryByRole('button', { name: /Update/ })).toBeNull();
});

it('lets a subject whose install failed with no offer left try again through its own check, and offers none where it has no check', () => {
  // The desktop app's updater ends a failed install in `error` and drops the offer: its container has no install action.
  const failed = modelFromDesktopState({
    phase: 'error', latest: null, channel: 'test', prereleases: true, skippedVersion: null, interactive: true,
    autoUpdate: false, checkedAt: CHECKED, hostActions: ['check', 'prereleases', 'auto_update', 'install'],
  }, { current: '3.2.8-rc.2', installFailed: true });
  const check = vi.fn();
  const both = vi.fn();
  // The instance's install did not finish either, and the shell would take no check of it now: no retry there.
  const stalled = instance({}, { result: { ok: false, target: '3.2.8rc4' } });
  render(<I18nextProvider i18n={i18n}>
    <UpdateSubjectsPanel instanceName="alex" instance={{ model: stalled, actions: {} }} app={{ model: failed, actions: { check: { run: check } } }} check={{ run: both }} />
  </I18nextProvider>);
  const thisApp = within(document.querySelector<HTMLElement>('[data-update-subject="app"]')!);
  const alex = within(document.querySelector<HTMLElement>('[data-update-subject="instance"]')!);
  expect(thisApp.getByText(en.update.failure.install.title)).toBeTruthy();
  fireEvent.click(thisApp.getByRole('button', { name: en.update.action.retry }));
  expect(check).toHaveBeenCalledOnce();
  expect(both).not.toHaveBeenCalled();
  expect(alex.getByText(en.update.failure.install.title)).toBeTruthy();
  expect(alex.queryByRole('button', { name: en.update.action.retry })).toBeNull();
});

it('keeps the single panel as it ships: "Current version", one "Update", the offer without a name', () => {
  render(<I18nextProvider i18n={i18n}><UpdatePanel model={app('available')} actions={{ update: { run: () => {} } }} /></I18nextProvider>);
  expect(screen.getByText(en.update.row.current)).toBeTruthy();
  expect(screen.getByRole('button', { name: en.update.action.update })).toBeTruthy();
  expect(screen.getByText(en.update.status.availableDetail)).toBeTruthy();
});

it('shows approved restart-blocked copy with a single Restart button in en and zh, and keeps old copy for install_failed and missing result', async () => {
  const blocked = { state: 'installed_restart_blocked' as const, installed_version: '3.2.11', running_version: '3.2.10' };
  const restart = vi.fn();
  const update = vi.fn();
  const check = vi.fn();

  // Blocked with restart action available (en).
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({ upgrade_result: blocked })} actions={{ update: { run: update }, restart: { run: restart }, check: { run: check } }} />
  </I18nextProvider>);
  expect(screen.getByText("The new version is installed, but Avibe couldn't restart by itself. Restart Avibe to finish the update.")).toBeTruthy();
  expect(screen.queryByText(en.update.failure.install.title)).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.retry })).toBeNull();
  fireEvent.click(screen.getByRole('button', { name: en.common.restart }));
  expect(restart).toHaveBeenCalledOnce();
  expect(update).not.toHaveBeenCalled();
  cleanup();

  // Blocked without restart action (e.g. non-manager or remote desktop panel): message only, no action button.
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({ upgrade_result: blocked })} actions={{ update: { run: update }, check: { run: check } }} />
  </I18nextProvider>);
  expect(screen.getByText("The new version is installed, but Avibe couldn't restart by itself. Restart Avibe to finish the update.")).toBeTruthy();
  expect(screen.queryByRole('button', { name: en.common.restart })).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.retry })).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();
  cleanup();

  // Blocked in zh.
  await i18n.changeLanguage('zh');
  try {
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={instance({ upgrade_result: blocked })} actions={{ restart: { run: restart } }} />
    </I18nextProvider>);
    expect(screen.getByText('新版本已安装，但没能自动重启。请重启 Avibe 完成更新。')).toBeTruthy();
    expect(screen.queryByText(zh.update.failure.install.title)).toBeNull();
    expect(screen.getByRole('button', { name: zh.common.restart })).toBeTruthy();
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
  }

  // install_failed keeps old failure copy.
  const failed = { state: 'install_failed' as const, installed_version: null, running_version: '3.2.10' };
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({}, { result: { ok: false, target: '3.2.11', outcome: failed } })} actions={{ update: { run: update }, restart: { run: restart } }} />
  </I18nextProvider>);
  expect(screen.getByText(en.update.failure.install.title)).toBeTruthy();
  expect(screen.getByRole('button', { name: en.update.action.retry })).toBeTruthy();
  expect(screen.queryByRole('button', { name: en.common.restart })).toBeNull();
  cleanup();

  // Missing upgrade_result (old server) keeps old behavior.
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({}, { result: { ok: false, target: '3.2.11' } })} actions={{ update: { run: update }, restart: { run: restart } }} />
  </I18nextProvider>);
  expect(screen.getByText(en.update.failure.install.title)).toBeTruthy();
  expect(screen.getByRole('button', { name: en.update.action.retry })).toBeTruthy();
});
it('renders self_update_block with Latest version label, hidden auto-update row, kept pre-release row, and origin-checked tappable link', async () => {
  const snapshot = windowsPipFixture.snapshot as UpdateSnapshot;
  const update = vi.fn();
  const restart = vi.fn();

  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel
      model={modelFromRuntime(snapshot, { ...idle, prereleases: false, autoUpdate: true })}
      actions={{ update: { run: update }, restart: { run: restart }, check: { run: () => {} }, setPrereleases: () => {}, setAutoUpdate: () => {} }}
    />
  </I18nextProvider>);
  const note = screen.getByRole('status');
  const noteParagraph = note.querySelector('p')!;
  expect(noteParagraph.textContent).toBe(snapshot.self_update_block!.message);
  expect(noteParagraph.className).toContain('select-text');
  const enLink = within(note).getByRole('link', { name: 'https://avibe.bot/#download' });
  expect(enLink.getAttribute('href')).toBe('https://avibe.bot/#download');
  expect(enLink.getAttribute('target')).toBe('_blank');
  expect(enLink.getAttribute('rel')).toBe('noreferrer');
  expect(enLink.className).toContain('break-all');
  expect(within(note).getAllByRole('link')).toHaveLength(1);
  // Row label is "Latest version" (not "Update to"), with release notes link preserved; auto-update hidden, pre-release kept.
  expect(screen.getByText(en.update.row.latest)).toBeTruthy();
  expect(screen.queryByText(en.update.row.offered)).toBeNull();
  expect(screen.getByText('3.2.12')).toBeTruthy();
  expect(screen.getByRole('link', { name: /3\.2\.13/ })).toBeTruthy();
  expect(screen.getByText(en.update.setting.prereleases)).toBeTruthy();
  expect(screen.queryByText(en.update.setting.autoUpdate)).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();
  expect(screen.queryByRole('button', { name: en.update.action.retry })).toBeNull();
  expect(screen.queryByRole('button', { name: en.common.restart })).toBeNull();
  cleanup();

  // Remote standalone Windows pip instance in the two-subject desktop panel: Latest version, tappable link, no Update button.
  const { alex, thisApp } = mount(
    { model: modelFromRuntime(snapshot, { ...idle, prereleases: false, autoUpdate: true }), actions: { update: { run: update } } },
    { model: app('available'), actions: { update: { run: () => {} } } },
  );
  expect(alex.getByText(en.update.row.latest)).toBeTruthy();
  expect(alex.getByRole('link', { name: 'https://avibe.bot/#download' }).getAttribute('href')).toBe('https://avibe.bot/#download');
  expect(alex.queryByRole('button', { name: /Update/ })).toBeNull();
  expect(thisApp.getByRole('button', { name: 'Update this app' })).toBeTruthy();
  cleanup();

  // Foreign origin, http downgrade, trailing ASCII punctuation, and URL-less messages.
  const renderBlockMessage = (message: string) => {
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={modelFromRuntime({ ...snapshot, self_update_block: { code: 'windows_pip_install', message } }, idle)}
        actions={{ update: { run: update } }}
      />
    </I18nextProvider>);
    return screen.getByRole('status');
  };

  const foreignNote = renderBlockMessage('Download from https://evil.example/download or http://avibe.bot/#download.');
  expect(foreignNote.querySelector('p')?.textContent).toBe('Download from https://evil.example/download or http://avibe.bot/#download.');
  expect(within(foreignNote).queryAllByRole('link')).toHaveLength(0);
  cleanup();

  const plainNote = renderBlockMessage('This installation cannot update itself in place.');
  expect(plainNote.querySelector('p')?.textContent).toBe('This installation cannot update itself in place.');
  expect(within(plainNote).queryAllByRole('link')).toHaveLength(0);
  cleanup();

  const punctuatedNote = renderBlockMessage('Use the desktop app (https://avibe.bot/#download).');
  expect(punctuatedNote.querySelector('p')?.textContent).toBe('Use the desktop app (https://avibe.bot/#download).');
  expect(within(punctuatedNote).getByRole('link', { name: 'https://avibe.bot/#download' }).getAttribute('href')).toBe('https://avibe.bot/#download');
  cleanup();

  // Chinese localized message: Chinese text stays outside the anchor, CJK punctuation not swallowed, row label is 最新版本.
  const zhMessage = '这个 Avibe 是用 pip 安装的，在 Windows 上无法自己更新。在 Windows 上请使用 Avibe 桌面端：https://avibe.bot/?lang=zh#download';
  await i18n.changeLanguage('zh');
  try {
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={modelFromRuntime({
          ...snapshot,
          self_update_block: { code: 'windows_pip_install', message: zhMessage },
        }, { ...idle, prereleases: false, autoUpdate: true })}
        actions={{ update: { run: update }, setPrereleases: () => {}, setAutoUpdate: () => {} }}
      />
    </I18nextProvider>);
    const zhNote = screen.getByRole('status');
    expect(zhNote.querySelector('p')?.textContent).toBe(zhMessage);
    const zhLink = within(zhNote).getByRole('link', { name: 'https://avibe.bot/?lang=zh#download' });
    expect(zhLink.getAttribute('href')).toBe('https://avibe.bot/?lang=zh#download');
    expect(zhLink.textContent).toBe('https://avibe.bot/?lang=zh#download');
    expect(screen.getByText(zh.update.row.latest)).toBeTruthy();
    expect(screen.queryByText(zh.update.row.offered)).toBeNull();
    expect(screen.getByText(zh.update.setting.prereleases)).toBeTruthy();
    expect(screen.queryByText(zh.update.setting.autoUpdate)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.update.action.update })).toBeNull();
    cleanup();

    const zhCjkPunct = renderBlockMessage(`${zhMessage}。`);
    expect(zhCjkPunct.querySelector('p')?.textContent).toBe(`${zhMessage}。`);
    expect(within(zhCjkPunct).getByRole('link', { name: 'https://avibe.bot/?lang=zh#download' }).getAttribute('href')).toBe('https://avibe.bot/?lang=zh#download');
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
  }
});

it('shows the single paused auto-update sentence in en and zh with the Update button, and hides it when not paused', async () => {
  const paused = {
    state: 'paused' as const,
    target_version: '3.2.8rc4',
    count: 3,
    reason: 'install_failed',
    next_attempt_at: null,
    required_bytes: 1024 * 1024 * 1024,
    available_bytes: 128 * 1024 * 1024,
    path: '/var/lib/avibe',
    cache_hint_eligible: true,
  };
  const update = vi.fn();
  const actions = { update: { run: update }, check: { run: () => {} }, setPrereleases: () => {}, setAutoUpdate: () => {} };

  // Paused in en: verbatim sentence in neutral quiet style, Update button unchanged, no space-related text.
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({ auto_update_status: paused }, { autoUpdate: true })} actions={actions} />
  </I18nextProvider>);
  const enNote = screen.getByRole('status');
  expect(enNote.textContent).toBe("Automatic update didn't succeed and is paused. Press Update to try again.");
  expect(enNote.className).toContain('border-edge');
  expect(enNote.className).not.toContain('border-gold');
  expect(enNote.querySelector('p')?.className).toContain('font-normal');
  expect(screen.queryByText(en.update.status.available)).toBeNull();
  expect(document.body.textContent).not.toMatch(/space|disk|GiB|MiB|\/var\/lib\/avibe/i);
  fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
  expect(update).toHaveBeenCalledOnce();
  cleanup();

  // Paused in zh: verbatim sentence and 更新 button.
  await i18n.changeLanguage('zh');
  try {
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={instance({ auto_update_status: paused }, { autoUpdate: true })} actions={actions} />
    </I18nextProvider>);
    const zhNote = screen.getByRole('status');
    expect(zhNote.textContent).toBe('自动更新没有成功，已暂停。可以点「更新」再试一次。');
    expect(screen.queryByText(zh.update.status.available)).toBeNull();
    expect(screen.getByRole('button', { name: zh.update.action.update })).toBeTruthy();
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
  }

  // Hidden when status is ok, retrying for the first times, absent, or a newer release is offered.
  for (const extra of [
    {},
    { auto_update_status: { state: 'ok' as const } },
    { auto_update_status: { state: 'retrying' as const, target_version: '3.2.8rc4', count: 1, reason: 'install_failed', next_attempt_at: 1800000000 } },
    { latest: '3.2.9', auto_update_status: paused },
  ]) {
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={instance(extra, { autoUpdate: true })} actions={actions} />
    </I18nextProvider>);
    expect(screen.queryByText("Automatic update didn't succeed and is paused. Press Update to try again.")).toBeNull();
    expect(screen.getByText(en.update.status.available)).toBeTruthy();
    expect(screen.getByRole('button', { name: en.update.action.update })).toBeTruthy();
    cleanup();
  }

  // Hidden when "Update automatically" is OFF, even if status is paused (both via modelFromRuntime and direct model).
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({ auto_update: true, auto_update_status: paused }, { autoUpdate: false })} actions={actions} />
  </I18nextProvider>);
  expect(screen.queryByText("Automatic update didn't succeed and is paused. Press Update to try again.")).toBeNull();
  expect(screen.getByText(en.update.status.available)).toBeTruthy();
  expect(screen.getByRole('button', { name: en.update.action.update })).toBeTruthy();
  cleanup();

  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel
      model={{
        ...instance({ auto_update_status: paused }, { autoUpdate: false }),
        status: { kind: 'auto-update-paused', version: '3.2.8rc4' },
      }}
      actions={actions}
    />
  </I18nextProvider>);
  expect(screen.queryByText("Automatic update didn't succeed and is paused. Press Update to try again.")).toBeNull();
  expect(screen.getByText(en.update.status.available)).toBeTruthy();
  expect(screen.getByRole('button', { name: en.update.action.update })).toBeTruthy();
  cleanup();

  // Hidden when up to date.
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel model={instance({ current: '3.2.8rc4', has_update: false, auto_update_status: paused }, { autoUpdate: true })} actions={actions} />
  </I18nextProvider>);
  expect(screen.queryByText("Automatic update didn't succeed and is paused. Press Update to try again.")).toBeNull();
  expect(screen.getByText(en.update.status.current)).toBeTruthy();
  cleanup();

  // Two-subject desktop panel shows the paused sentence only while auto-update is ON and hides it when OFF.
  const updateInstance = vi.fn();
  const { alex } = mount(
    { model: instance({ auto_update_status: paused }, { autoUpdate: true }), actions: { update: { run: updateInstance } } },
    { model: app('current'), actions: {} },
  );
  expect(alex.getByRole('status').textContent).toBe("Automatic update didn't succeed and is paused. Press Update to try again.");
  fireEvent.click(alex.getByRole('button', { name: 'Update alex' }));
  expect(updateInstance).toHaveBeenCalledOnce();
  cleanup();

  const offSubjects = mount(
    { model: instance({ auto_update: true, auto_update_status: paused }, { autoUpdate: false }), actions: { update: { run: updateInstance } } },
    { model: app('current'), actions: {} },
  );
  expect(offSubjects.alex.queryByText("Automatic update didn't succeed and is paused. Press Update to try again.")).toBeNull();
  expect(offSubjects.alex.getByText(en.update.status.available)).toBeTruthy();
  expect(offSubjects.alex.getByRole('button', { name: 'Update alex' })).toBeTruthy();
});

it('says that too many programs are running, in the same words after a pressed and an automatic update, with Update to press', async () => {
  const words = {
    en: ['Too many programs are running to update', "This computer limits how many programs can run at once, and the limit is reached, so the update can't start. Close some you don't need, such as browsers left in the background, then select “Update” again."],
    zh: ['同时运行的程序太多，更新没有成功', '这台电脑能同时运行的程序有上限，现在已经用满，更新程序启动不了。关掉一些不用的，比如留在后台的浏览器，再点「更新」。'],
  };
  const pressed = instance({}, { result: { ok: false, target: '3.2.8rc4', installFailure: 'process_limit' } });
  const automatic = instance({
    auto_update_status: { state: 'retrying', target_version: '3.2.8rc4', count: 3, reason: 'process_limit', next_attempt_at: 1800000000 },
  }, { autoUpdate: true });
  try {
    for (const [lang, catalog] of [['en', en], ['zh', zh]] as const) {
      await i18n.changeLanguage(lang);
      for (const model of [pressed, automatic]) {
        const update = vi.fn();
        render(<I18nextProvider i18n={i18n}>
          <UpdatePanel model={model} actions={{ update: { run: update }, check: { run: () => {} } }} />
        </I18nextProvider>);
        expect([...screen.getByRole('alert').querySelectorAll('p')].map((p) => p.textContent)).toEqual(words[lang]);
        expect(screen.queryByRole('button', { name: catalog.update.action.retry })).toBeNull();
        fireEvent.click(screen.getByRole('button', { name: catalog.update.action.update }));
        expect(update).toHaveBeenCalledOnce();
        cleanup();
      }
    }
  } finally {
    await i18n.changeLanguage('en');
  }

  // Beside another subject the button names the instance it updates.
  const named = mount({ model: automatic, actions: { update: { run: () => {} } } }, { model: app('current'), actions: {} });
  expect(named.alex.getByRole('alert').textContent).toBe(words.en.join(''));
  expect(named.alex.getByRole('button', { name: 'Update alex' })).toBeTruthy();
  cleanup();

  // A viewer who may not install reads the reason, and is not offered a retry that would only check again.
  render(<I18nextProvider i18n={i18n}><UpdatePanel model={automatic} actions={{ check: { run: () => {} } }} /></I18nextProvider>);
  expect(screen.getByText(words.en[0])).toBeTruthy();
  expect(screen.queryByRole('button', { name: en.update.action.retry })).toBeNull();
});

it('asks for free space without the database sentence, which is true of program layers only', () => {
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel
      model={instance({}, { result: { ok: false, target: '3.2.8rc4', installFailure: 'insufficient_free_space' } })}
      actions={{ update: { run: () => {} } }}
    />
  </I18nextProvider>);
  expect(screen.getByRole('alert').textContent).toBe('Not enough free space to updateFree up some space, then press Update.');
  expect(screen.getByRole('button', { name: en.update.action.update })).toBeTruthy();
});

it('shows neutral starting state and the exact shared database_migrating sentence in en and zh', async () => {
  render(<I18nextProvider i18n={i18n}>
    <UpdatePanel
      model={instance({}, { migrating: true })}
      actions={{ check: { run: () => {}, disabled: true }, update: { run: () => {}, disabled: true } }}
    />
  </I18nextProvider>);
  const enStatus = screen.getByRole('status');
  expect(enStatus.textContent).toContain(en.common.starting);
  expect(enStatus.textContent).toContain(en.common.databaseMigrating);
  expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();
  cleanup();

  await i18n.changeLanguage('zh');
  try {
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, { migrating: true })}
        actions={{ check: { run: () => {}, disabled: true }, update: { run: () => {}, disabled: true } }}
      />
    </I18nextProvider>);
    const zhStatus = screen.getByRole('status');
    expect(zhStatus.textContent).toContain(zh.common.starting);
    expect(zhStatus.textContent).toContain(zh.common.databaseMigrating);
    expect(screen.queryByRole('button', { name: zh.update.action.update })).toBeNull();
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
  }
});

it('shows the exact slow-install line under the spinner after 5 minutes in en and zh, clamps clock skew, and hides it when disconnected or for Desktop own updater', async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date('2026-12-23T04:00:00Z'));
  const enSlow = 'This is taking longer than usual. The network may be slow or blocked. Avibe keeps trying, and your current version keeps working.';
  const zhSlow = '比平时久一些，可能是网络慢或不通。Avibe 会继续尝试，当前版本照常可用。';
  try {
    const view = render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={instance({}, { installing: true })} actions={{}} />
    </I18nextProvider>);
    expect(screen.getByText(en.update.status.installing)).toBeTruthy();
    expect(screen.queryByText(enSlow)).toBeNull();

    await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60_000 - 1000); });
    expect(screen.queryByText(enSlow)).toBeNull();

    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(screen.getByText(enSlow)).toBeTruthy();

    // Disconnected hides the slow-network line even if installStartedAt is absent.
    view.rerender(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={instance({}, { installing: true, disconnected: true })} actions={{}} />
    </I18nextProvider>);
    expect(screen.queryByText(enSlow)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60_000); });
    expect(screen.queryByText(enSlow)).toBeNull();

    // Leaving installing clears the notice immediately.
    view.rerender(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={instance({}, { restarting: true })} actions={{}} />
    </I18nextProvider>);
    expect(screen.queryByText(enSlow)).toBeNull();
    cleanup();

    // Server clock ahead by 15 minutes still clamps the wait to 5 minutes.
    const futureStart = new Date(Date.now() + 15 * 60_000).toISOString();
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({ install: { phase: 'installing', target: '3.2.8rc4', started_at: futureStart } }, {})}
        actions={{}}
      />
    </I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(5 * 60_000 - 1000); });
    expect(screen.queryByText(enSlow)).toBeNull();
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(screen.getByText(enSlow)).toBeTruthy();
    cleanup();

    // Desktop's own updater (post-download installing) never shows the slow-network line.
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={modelFromDesktopState({
          phase: 'installing', latest: '3.2.9', channel: 'stable', skippedVersion: null, interactive: true,
        }, { current: '3.2.8', checkedAt: null, installFailed: false, hidden: false })}
        actions={{}}
      />
    </I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(10 * 60_000); });
    expect(screen.getByText(en.update.status.installing)).toBeTruthy();
    expect(screen.queryByText(enSlow)).toBeNull();
    cleanup();

    // Reopening/reloading 6 minutes after server started_at shows the zh notice immediately.
    await i18n.changeLanguage('zh');
    const startedSixMinutesAgo = new Date(Date.now() - 6 * 60_000).toISOString();
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({ install: { phase: 'installing', target: '3.2.8rc4', started_at: startedSixMinutesAgo } }, {})}
        actions={{}}
      />
    </I18nextProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(zh.update.status.installing)).toBeTruthy();
    expect(screen.getByText(zhSlow)).toBeTruthy();
  } finally {
    await i18n.changeLanguage('en');
    vi.useRealTimers();
    cleanup();
  }
});

it('UpdatePanel shows the one-line post-rollback notice in EN and ZH across offline/error/disabled/available states and hides it once dismissed', async () => {
  try {
    const rolled = modelFromDesktopState({
      phase: 'current',
      latest: null,
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: false,
      rolledBackFrom: '3.2.15-rc.18',
    }, { current: '3.2.15-rc.17' });
    expect(rolled.status).toEqual({ kind: 'rolled-back', version: '3.2.15rc18' });

    render(<I18nextProvider i18n={i18n}><UpdatePanel model={rolled} actions={{}} /></I18nextProvider>);
    expect(screen.getByText(i18n.t('update.status.rolledBack', { version: '3.2.15rc18' }))).toBeTruthy();
    expect(screen.queryByRole('button', { name: i18n.t('update.action.update') })).toBeNull();
    cleanup();

    await i18n.changeLanguage('zh');
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={rolled} actions={{}} /></I18nextProvider>);
    expect(screen.getByText(i18n.t('update.status.rolledBack', { version: '3.2.15rc18' }))).toBeTruthy();
    cleanup();
    await i18n.changeLanguage('en');

    // Background startup check (non-interactive checking) shows only the one rollback line with no height jump.
    const bgChecking = modelFromDesktopState({
      phase: 'checking',
      latest: null,
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: false,
      rolledBackFrom: '3.2.15-rc.18',
    }, { current: '3.2.15-rc.17' });
    expect(bgChecking.status).toEqual({ kind: 'rolled-back', version: '3.2.15rc18' });
    expect(bgChecking.rolledBackFrom).toBeNull();

    // Explicit interactive check keeps the rollback warning while showing the checking spinner.
    const manualChecking = modelFromDesktopState({
      phase: 'checking',
      latest: null,
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: true,
      rolledBackFrom: '3.2.15-rc.18',
    }, { current: '3.2.15-rc.17' });
    expect(manualChecking.status).toEqual({ kind: 'checking' });
    expect(manualChecking.rolledBackFrom).toBe('3.2.15rc18');

    // Offline / startup discovery error and disabled updater still show the rollback notice instead of hiding it.
    for (const phase of ['error', 'disabled', 'idle'] as const) {
      const preserved = modelFromDesktopState({
        phase,
        latest: null,
        channel: 'test',
        prereleases: true,
        skippedVersion: '3.2.15-rc.18',
        interactive: false,
        rolledBackFrom: '3.2.15-rc.18',
      }, { current: '3.2.15-rc.17' });
      expect(preserved.status).toEqual({ kind: 'rolled-back', version: '3.2.15rc18' });
    }

    // After the user explicitly clicks Check while the rollback notice is open,
    // real check outcomes (`current`, `error`) render below the rollback warning.
    const checkedCurrent = modelFromDesktopState({
      phase: 'current',
      latest: null,
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: false,
      rolledBackFrom: '3.2.15-rc.18',
    }, { current: '3.2.15-rc.17', rollbackCheckRequested: true });
    expect(checkedCurrent.status).toEqual({ kind: 'current' });
    expect(checkedCurrent.rolledBackFrom).toBe('3.2.15rc18');
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={checkedCurrent} actions={{}} /></I18nextProvider>);
    expect(screen.getByText(i18n.t('update.status.rolledBack', { version: '3.2.15rc18' }))).toBeTruthy();
    expect(screen.getByText(i18n.t('update.status.current'))).toBeTruthy();
    cleanup();

    const checkedError = modelFromDesktopState({
      phase: 'error',
      latest: null,
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: false,
      rolledBackFrom: '3.2.15-rc.18',
    }, { current: '3.2.15-rc.17', rollbackCheckRequested: true });
    expect(checkedError.status).toEqual({ kind: 'check-failed' });
    expect(checkedError.rolledBackFrom).toBe('3.2.15rc18');
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={checkedError} actions={{}} /></I18nextProvider>);
    expect(screen.getByText(i18n.t('update.status.rolledBack', { version: '3.2.15rc18' }))).toBeTruthy();
    expect(screen.getByText(i18n.t('update.status.checkFailed'))).toBeTruthy();
    cleanup();

    // A newer release than the failed one is still offered while keeping the rollback warning visible.
    const newer = modelFromDesktopState({
      phase: 'available',
      latest: '3.2.15-rc.19',
      channel: 'test',
      prereleases: true,
      skippedVersion: '3.2.15-rc.18',
      interactive: false,
      rolledBackFrom: '3.2.15-rc.18',
    }, { current: '3.2.15-rc.17' });
    expect(newer.status).toEqual({ kind: 'available', version: '3.2.15rc19' });
    expect(newer.rolledBackFrom).toBe('3.2.15rc18');
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={newer} actions={{ update: { run: () => {} } }} /></I18nextProvider>);
    expect(screen.getByText(i18n.t('update.status.rolledBack', { version: '3.2.15rc18' }))).toBeTruthy();
    expect(screen.getByRole('button', { name: i18n.t('update.action.update') })).toBeTruthy();
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
  }
});

it('renders Python version requirement guidance with static copyable commands for posix/powershell and reason-only for RC/unverified', async () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
  const originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
  const writeText = vi.fn<(text: string) => Promise<void>>().mockResolvedValue(undefined);
  const execCommand = vi.fn<(commandId: string) => boolean>().mockReturnValue(true);
  // Isolate both native and fallback clipboard paths so tests never touch host clipboard.
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  Object.defineProperty(document, 'execCommand', { configurable: true, writable: true, value: execCommand });

  const failed = { state: 'install_failed' as const, installed_version: null, running_version: '3.2.8rc2' };
  const update = vi.fn();
  const actions = { update: { run: update }, check: { run: () => {} }, setPrereleases: () => {}, setAutoUpdate: () => {} };
  const posixCommand = "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'";
  const powershellCommand = 'irm https://avibe.bot/install.ps1 | iex';
  const zhPosixRestartWarning = '运行后 Avibe 会重启一次，正在做的事会断一下。';
  const enPosixRestartWarning = 'This restarts Avibe once and briefly interrupts your tasks.';

  try {
    // Chinese POSIX: exact approved copy, copyable POSIX --restart command, POSIX-only restart warning, small venv hint, no Retry/Update or data promise.
    await i18n.changeLanguage('zh');
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, {
          result: {
            ok: false,
            target: '3.2.8rc4',
            outcome: failed,
            pythonRequirement: { current: '3.10', minimum: '3.12', installer: 'posix' },
          },
        })}
        actions={actions}
      />
    </I18nextProvider>);
    const zhPosix = screen.getByRole('alert');
    expect(zhPosix.querySelector('p')?.textContent).toBe(
      '新版本要用 Python 3.12 或以上，这里的 Avibe 用的是 3.10，所以没有更新。现在这一版照常能用。想更新的话，在运行 Avibe 的电脑上打开终端，运行：',
    );
    expect(zhPosix.querySelector('code')?.textContent).toBe(posixCommand);
    expect(within(zhPosix).getByText(zhPosixRestartWarning)).toBeTruthy();
    expect(within(zhPosix).getByText('如果你在虚拟环境里，先退出它。')).toBeTruthy();
    expect(screen.queryByText(zh.update.failure.install.title)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.update.action.retry })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.update.action.update })).toBeNull();
    expect(zhPosix.textContent).not.toMatch(/设置|数据|保留/);

    fireEvent.click(within(zhPosix).getByRole('button', { name: zh.common.copy }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(posixCommand));
    expect(await within(zhPosix).findByRole('button', { name: zh.common.copied })).toBeTruthy();
    cleanup();

    // Chinese PowerShell: explicitly names PowerShell, dynamic versions, official PowerShell command, no restart warning.
    writeText.mockClear();
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, {
          result: {
            ok: false,
            target: '3.2.8rc4',
            outcome: failed,
            pythonRequirement: { current: '3.9', minimum: '3.13', installer: 'powershell' },
          },
        })}
        actions={actions}
      />
    </I18nextProvider>);
    const zhPs = screen.getByRole('alert');
    expect(zhPs.querySelector('p')?.textContent).toBe(
      '新版本要用 Python 3.13 或以上，这里的 Avibe 用的是 3.9，所以没有更新。现在这一版照常能用。想更新的话，在运行 Avibe 的电脑上打开 PowerShell，运行：',
    );
    expect(zhPs.querySelector('code')?.textContent).toBe(powershellCommand);
    expect(within(zhPs).queryByText(zhPosixRestartWarning)).toBeNull();
    expect(zhPs.textContent).not.toContain('重启');
    expect(within(zhPs).getByText('如果你在虚拟环境里，先退出它。')).toBeTruthy();
    fireEvent.click(within(zhPs).getByRole('button', { name: zh.common.copy }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(powershellCommand));
    cleanup();

    // Chinese RC/custom/unverified (installer: null): reason and still-usable sentence only; no command, restart warning, Copy, or venv hint.
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, {
          result: {
            ok: false,
            target: '3.2.8rc4',
            outcome: failed,
            pythonRequirement: { current: '3.10', minimum: '3.12', installer: null },
          },
        })}
        actions={actions}
      />
    </I18nextProvider>);
    const zhRc = screen.getByRole('alert');
    expect(zhRc.querySelector('p')?.textContent).toBe(
      '新版本要用 Python 3.12 或以上，这里的 Avibe 用的是 3.10，所以没有更新。现在这一版照常能用。',
    );
    expect(zhRc.querySelector('code')).toBeNull();
    expect(within(zhRc).queryByRole('button', { name: zh.common.copy })).toBeNull();
    expect(within(zhRc).queryByText(zhPosixRestartWarning)).toBeNull();
    expect(within(zhRc).queryByText('如果你在虚拟环境里，先退出它。')).toBeNull();
    expect(screen.queryByRole('button', { name: zh.update.action.retry })).toBeNull();
    cleanup();

    // English POSIX, PowerShell (explicitly named, no restart claim), RC (reason only), and inline copy-failed fallback.
    await i18n.changeLanguage('en');
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, {
          result: {
            ok: false,
            target: '3.2.8rc4',
            outcome: failed,
            pythonRequirement: { current: '3.10', minimum: '3.12', installer: 'posix' },
          },
        })}
        actions={actions}
      />
    </I18nextProvider>);
    const enPosix = screen.getByRole('alert');
    expect(enPosix.querySelector('p')?.textContent).toBe(
      "The new version needs Python 3.12 or newer, and this Avibe uses 3.10, so it wasn't updated. Your current version still works. To update, open a terminal on the computer running Avibe and run:",
    );
    expect(enPosix.querySelector('code')?.textContent).toBe(posixCommand);
    expect(within(enPosix).getByText(enPosixRestartWarning)).toBeTruthy();
    expect(within(enPosix).getByText("If you're in a virtual environment, deactivate it first.")).toBeTruthy();
    expect(enPosix.textContent).not.toMatch(/settings|data|kept|preserved/i);

    writeText.mockRejectedValueOnce(new Error('denied'));
    execCommand.mockReturnValueOnce(false);
    fireEvent.click(within(enPosix).getByRole('button', { name: en.common.copy }));
    expect(await within(enPosix).findByText(en.common.copyFailed)).toBeTruthy();
    cleanup();

    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, {
          result: {
            ok: false,
            target: '3.2.8rc4',
            outcome: failed,
            pythonRequirement: { current: '3.10', minimum: '3.12', installer: 'powershell' },
          },
        })}
        actions={actions}
      />
    </I18nextProvider>);
    const enPs = screen.getByRole('alert');
    expect(enPs.querySelector('p')?.textContent).toBe(
      "The new version needs Python 3.12 or newer, and this Avibe uses 3.10, so it wasn't updated. Your current version still works. To update, open PowerShell on the computer running Avibe and run:",
    );
    expect(enPs.querySelector('code')?.textContent).toBe(powershellCommand);
    expect(within(enPs).queryByText(enPosixRestartWarning)).toBeNull();
    expect(enPs.textContent).not.toMatch(/restart/i);
    cleanup();

    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel
        model={instance({}, {
          result: {
            ok: false,
            target: '3.2.8rc4',
            outcome: failed,
            pythonRequirement: { current: '3.10', minimum: '3.12', installer: null },
          },
        })}
        actions={actions}
      />
    </I18nextProvider>);
    const enRc = screen.getByRole('alert');
    expect(enRc.querySelector('p')?.textContent).toBe(
      "The new version needs Python 3.12 or newer, and this Avibe uses 3.10, so it wasn't updated. Your current version still works.",
    );
    expect(enRc.querySelector('code')).toBeNull();
    expect(within(enRc).queryByRole('button', { name: en.common.copy })).toBeNull();
    expect(within(enRc).queryByText(enPosixRestartWarning)).toBeNull();
    expect(within(enRc).queryByText("If you're in a virtual environment, deactivate it first.")).toBeNull();
    expect(update).not.toHaveBeenCalled();
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
    if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
    else delete (navigator as { clipboard?: unknown }).clipboard;
    if (originalExecCommand) Object.defineProperty(document, 'execCommand', originalExecCommand);
    else delete (document as { execCommand?: unknown }).execCommand;
  }
});

it('renders all program layer states in en and zh, and changes nothing when program_layer is absent', async () => {
  const quiet = { requesting: false, error: null, timedOut: false, disconnected: false };
  const relay = (info: Partial<UpdateSnapshot> = {}) => modelFromDesktopRelay({
    current: '3.3.0rc11',
    latest: null,
    has_update: false,
    error: null,
    managed_by: 'desktop',
    phase: 'current',
    desktop_version: '3.3.0rc11',
    prereleases: true,
    auto_update: false,
    checked_at: CHECKED,
    host_actions: ['check', 'prereleases', 'auto_update', 'install'],
    ...info,
  }, quiet, 'this-desktop');

  const layer = (patch: Partial<ProgramLayerStatus> = {}): ProgramLayerStatus => ({
    active: null,
    sealed_version: '3.3.0rc11',
    ready: null,
    left: null,
    change: null,
    ...patch,
  });

  const view = (patch: Partial<{
    layerOffered: boolean;
    requesting: boolean;
    error: string | null;
    waiting: boolean;
    fromVersion: string | null;
    timedOut: boolean;
    followTimedOut: boolean;
  }> = {}) => ({
    layerOffered: false,
    requesting: false,
    error: null,
    waiting: false,
    fromVersion: null,
    timedOut: false,
    followTimedOut: false,
    ...patch,
  });

  try {
    // Absent program_layer: identical to existing panel, and Row keeps items-center without flex-wrap (finding 9).
    const withoutLayer = withProgramLayer(
      relay({ phase: 'available', latest: '3.3.0rc12', has_update: true }),
      undefined,
      '3.3.0rc11',
      view(),
    );
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={withoutLayer} actions={{ update: { run: () => {} } }} />
    </I18nextProvider>);
    expect(screen.getByText('3.3.0rc11')).toBeTruthy();
    expect(screen.getByText(en.update.status.availableDetail)).toBeTruthy();
    const nonLayerOfferedRow = screen.getByText(en.update.row.offered).parentElement!;
    expect(nonLayerOfferedRow.className).toContain('items-center');
    expect(nonLayerOfferedRow.className).not.toContain('items-start');
    expect(nonLayerOfferedRow.lastElementChild?.className).not.toContain('flex-wrap');
    cleanup();

    // Points 1 & 2: running a layer with a newer ready layer (singular 1 change + 1 touch).
    const update = vi.fn();
    const readyOne = withProgramLayer(
      relay({ current: '3.3.0rc11.post7301' }),
      layer({
        active: '7301-aaaa11112222',
        ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: ['vault'], changes: 1 },
      }),
      '3.3.0rc11.post7301',
      view({ layerOffered: true }),
    );
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={readyOne} actions={{ update: { run: update } }} />
    </I18nextProvider>);
    expect(screen.getByText('3.3.0rc11 · 7301')).toBeTruthy();
    const layerOfferedRow = screen.getByText(en.update.row.offered).parentElement!;
    expect(layerOfferedRow.className).toContain('items-start');
    expect(layerOfferedRow.lastElementChild?.className).toContain('flex-wrap');
    const compareLink = screen.getByRole('link', { name: /3\.3\.0rc11 · 7305/ });
    expect(compareLink.getAttribute('href')).toBe('https://github.com/avibe-bot/avibe/compare/aaaa11112222...ecea7b1e0362');
    expect(screen.getByText(en.update.status.available)).toBeTruthy();
    expect(screen.getByText(
      '1 change since the version you have, already downloaded. Avibe stops for a few seconds, and running work may be interrupted. It changes the Vault. The database is backed up first.',
    )).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
    expect(update).toHaveBeenCalledOnce();
    cleanup();

    // Non-manager (no actions.update): no Update button appears.
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={readyOne} actions={{}} />
    </I18nextProvider>);
    expect(screen.queryByRole('button', { name: en.update.action.update })).toBeNull();
    cleanup();

    // Point 2 plural (4 changes, 2 touches) in en and zh.
    const readyFour = withProgramLayer(
      relay(),
      layer({
        ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: ['vault', 'sign-in'], changes: 4 },
      }),
      '3.3.0rc11',
      view({ layerOffered: true }),
    );
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={readyFour} actions={{ update: { run: () => {} } }} /></I18nextProvider>);
    expect(screen.getByRole('link', { name: /3\.3\.0rc11 · 7305/ }).getAttribute('href'))
      .toBe('https://github.com/avibe-bot/avibe/compare/gh-v3.3.0rc11...ecea7b1e0362');
    expect(screen.getByText(
      '4 changes since the version you have, already downloaded. Avibe stops for a few seconds, and running work may be interrupted. It changes the Vault and sign-in. The database is backed up first.',
    )).toBeTruthy();
    cleanup();

    await i18n.changeLanguage('zh');
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={readyFour} actions={{ update: { run: () => {} } }} />
    </I18nextProvider>);
    expect(screen.getByText(
      '比现在多 4 处改动，已经下载好。更新时 Avibe 停几秒，正在进行的工作可能中断。这次改到了保险库和登录，更新前会先备份数据库。',
    )).toBeTruthy();
    cleanup();

    // 1 touch in zh.
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={readyOne} actions={{ update: { run: () => {} } }} />
    </I18nextProvider>);
    expect(screen.getByText(
      '比现在多 1 处改动，已经下载好。更新时 Avibe 停几秒，正在进行的工作可能中断。这次改到了保险库，更新前会先备份数据库。',
    )).toBeTruthy();
    cleanup();

    // A change of the database stops Avibe for longer, and says so.
    const database = withProgramLayer(
      relay(),
      layer({ ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: ['database'], changes: 4 } }),
      '3.3.0rc11',
      view({ layerOffered: true }),
    );
    for (const [language, words] of [
      ['zh', '比现在多 4 处改动，已经下载好。更新时 Avibe 停半分钟左右，正在进行的工作可能中断。这次改到了数据库，更新前会先备份数据库。'],
      ['en', '4 changes since the version you have, already downloaded. Avibe stops for about half a minute, and running work may be interrupted. It changes the database. The database is backed up first.'],
    ] as const) {
      await i18n.changeLanguage(language);
      render(<I18nextProvider i18n={i18n}>
        <UpdatePanel model={database} actions={{ update: { run: () => {} } }} />
      </I18nextProvider>);
      expect(screen.getByText(words)).toBeTruthy();
      cleanup();
    }
    await i18n.changeLanguage('zh');

    // Running a layer with nothing newer shows up to date and no footer buttons.
    const runningCurrent = withProgramLayer(
      relay({ current: '3.3.0rc11.post7301' }),
      layer({ active: '7301-aaaa11112222' }),
      '3.3.0rc11.post7301',
      view(),
    );
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={runningCurrent} actions={{}} /></I18nextProvider>);
    expect(screen.getByText('3.3.0rc11 · 7301')).toBeTruthy();
    expect(screen.getByText(zh.update.status.current)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.update.action.update })).toBeNull();
    cleanup();

    // Point 4: restarting hides Update; updated copy renders formatted version.
    const restarting = withProgramLayer(
      relay({ current: '3.3.0rc11.post7301' }),
      layer({
        active: '7301-aaaa11112222',
        ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: [], changes: 4 },
        change: 'changing',
      }),
      '3.3.0rc11.post7301',
      view({ layerOffered: true }),
    );
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={restarting} actions={{ update: { run: () => {} } }} />
    </I18nextProvider>);
    expect(screen.getByText(zh.update.status.restarting)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.update.action.update })).toBeNull();
    cleanup();

    await i18n.changeLanguage('en');
    const updatedLayer = withProgramLayer(
      relay({ current: '3.3.0rc11.post7305' }),
      layer({ active: '7305-ecea7b1e0362' }),
      '3.3.0rc11.post7305',
      view({ fromVersion: '3.3.0rc11' }),
    );
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={updatedLayer} actions={{}} /></I18nextProvider>);
    expect(screen.getByText('Updated to 3.3.0rc11 · 7305')).toBeTruthy();
    cleanup();

    // Point 5: refusal errors map to existing failures, and disk_full keeps the Update button.
    const gone = withProgramLayer(
      relay(),
      layer({ ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: [], changes: 2 } }),
      '3.3.0rc11',
      view({ layerOffered: true, error: 'no_update_available', fromVersion: '3.3.0rc11' }),
    );
    render(<I18nextProvider i18n={i18n}><UpdatePanel model={gone} actions={{}} /></I18nextProvider>);
    expect(screen.getByText(en.update.failure.gone.title)).toBeTruthy();
    cleanup();

    const diskFull = withProgramLayer(
      relay(),
      layer({ ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: [], changes: 2 } }),
      '3.3.0rc11',
      view({ layerOffered: true, error: 'disk_full', fromVersion: '3.3.0rc11' }),
    );
    const retryAfterFreeSpace = vi.fn();
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={diskFull} actions={{ update: { run: retryAfterFreeSpace } }} />
    </I18nextProvider>);
    expect(screen.getByText('Not enough free space to update')).toBeTruthy();
    expect(screen.getByText("Less than 10 GB is free, so the database can't be backed up first. Free up some space, then press Update.")).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.update.action.update }));
    expect(retryAfterFreeSpace).toHaveBeenCalledOnce();
    cleanup();

    await i18n.changeLanguage('zh');
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={diskFull} actions={{ update: { run: retryAfterFreeSpace } }} />
    </I18nextProvider>);
    expect(screen.getByText('电脑空间不够，先不更新')).toBeTruthy();
    expect(screen.getByText('可用空间不到 10 GB，更新前没法备份数据库。腾出一些空间后再点「更新」。')).toBeTruthy();
    expect(screen.getByRole('button', { name: zh.update.action.update })).toBeTruthy();
    cleanup();
    await i18n.changeLanguage('en');

    // Point 6 & finding 8a: left layer-failed and withdrawn with version and with version null in en and zh.
    const leftCases: Array<[ProgramLayerStatus['left'], 'en' | 'zh', string]> = [
      [{ version: '3.3.0rc11.post7303', why: 'failed' }, 'en', "Avibe couldn't change to 3.3.0rc11 · 7303, so it went back to this version. No data was deleted."],
      [{ version: null, why: 'failed' }, 'en', "Avibe couldn't change to the new version, so it went back to this version. No data was deleted."],
      [{ version: '3.3.0rc11.post7303', why: 'withdrawn' }, 'en', 'Avibe 3.3.0rc11 · 7303 was withdrawn, so Avibe went back to this version. No data was deleted.'],
      [{ version: null, why: 'withdrawn' }, 'en', 'The new version was withdrawn, so Avibe went back to this version. No data was deleted.'],
      [{ version: '3.3.0rc11.post7303', why: 'failed' }, 'zh', '没能换到 Avibe 3.3.0rc11 · 7303，已自动换回现在这个版本，没有删除任何数据。'],
      [{ version: null, why: 'failed' }, 'zh', '没能换到新版本，已自动换回现在这个版本，没有删除任何数据。'],
      [{ version: '3.3.0rc11.post7303', why: 'withdrawn' }, 'zh', 'Avibe 3.3.0rc11 · 7303 被撤回了，已自动换回现在这个版本，没有删除任何数据。'],
      [{ version: null, why: 'withdrawn' }, 'zh', '新版本被撤回了，已自动换回现在这个版本，没有删除任何数据。'],
    ];
    for (const [left, lng, expected] of leftCases) {
      await i18n.changeLanguage(lng);
      const m = withProgramLayer(relay(), layer({ left }), '3.3.0rc11', view());
      render(<I18nextProvider i18n={i18n}><UpdatePanel model={m} actions={{}} /></I18nextProvider>);
      expect(screen.getByRole('status').textContent).toBe(expected);
      expect(screen.getByRole('status').className).toContain('border-gold');
      cleanup();
    }

    // Point 7: newer desktop app beats ready layer and keeps release-notes link + app detail + Skip.
    await i18n.changeLanguage('en');
    const appNewer = withProgramLayer(
      relay({ current: '3.3.0rc11.post7301', phase: 'available', latest: '3.3.0rc12', has_update: true }),
      layer({
        active: '7301-aaaa11112222',
        ready: { name: '7305-ecea7b1e0362', version: '3.3.0rc11.post7305', touches: ['vault'], changes: 4 },
      }),
      '3.3.0rc11.post7301',
      view({ layerOffered: false }),
    );
    const skip = vi.fn();
    render(<I18nextProvider i18n={i18n}>
      <UpdatePanel model={appNewer} actions={{ update: { run: () => {} }, skip: { run: skip } }} />
    </I18nextProvider>);
    expect(screen.getByText(en.update.status.availableDetail)).toBeTruthy();
    expect(screen.getByRole('link', { name: /3\.3\.0rc12/ }).getAttribute('href'))
      .toBe('https://github.com/avibe-bot/avibe/releases/tag/gh-v3.3.0rc12');
    fireEvent.click(screen.getByRole('button', { name: en.dashboard.skipUpdate }));
    expect(skip).toHaveBeenCalledOnce();
  } finally {
    await i18n.changeLanguage('en');
    cleanup();
  }
});
