// @vitest-environment jsdom
// ui/design: desktop/status-dots/*; desktop/instances/instances-*, switching-*, offline-*.
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, expect, it, vi } from 'vitest';
import { desktopEn as en } from '../i18n/desktop';
import states from './__fixtures__/instance-client-v1/states.json';
import { InstanceSwitcherView, type InstanceSwitcherViewProps } from './InstanceSwitcherView';
import type { DesktopClientState, Instance } from './bridge';

const i18n = createInstance();
await i18n.init({ lng: 'en', resources: { en: { translation: en } }, interpolation: { escapeValue: false } });
afterEach(cleanup);

const item = (id: string, available: boolean, extra: Partial<Instance> = {}): Instance => ({
  id, name: id, host: `${id}.avibe.bot`, url: `https://${id}.avibe.bot`, relationship: 'owner', owner_email: null, available, ...extra,
});

const base = (instances: Instance[], patch: Partial<DesktopClientState> = {}): DesktopClientState => ({
  ...(states.signed_in as unknown as DesktopClientState),
  local: { ...states.signed_in.local, slug: 'max', instance_id: 'local' } as DesktopClientState['local'],
  catalog: { status: 'ready', instances },
  ...patch,
});

function view(state: DesktopClientState, extra: Partial<InstanceSwitcherViewProps> = {}) {
  const noop = () => {};
  const tree = (current: DesktopClientState) => <I18nextProvider i18n={i18n}><InstanceSwitcherView state={current} localInstanceId="local" busy={false} pendingId={null} failure={null}
    onSelect={noop} onLocal={noop} onCancel={noop} onRefresh={noop} onConsent={noop} onSignOut={noop} onAdd={noop} {...extra} /></I18nextProvider>;
  const { rerender } = render(tree(state));
  return (next: DesktopClientState) => rerender(tree(next));
}

/** The tone each row's dot reads as, or null when the column is empty. */
function tone(id: string) {
  const row = document.querySelector(`[data-instance-id="${id}"]`)!;
  const column = row.querySelector('[data-line-glyph]');
  expect(column).toBeTruthy();
  const dot = column!.querySelector('[data-status-indicator]');
  if (!dot) return null;
  return dot.classList.contains('bg-mint') ? 'running' : dot.classList.contains('bg-gold') ? 'connecting' : dot.classList.contains('bg-muted') ? 'stopped' : 'unknown';
}

const studio = item('studio', true);
const committed = { kind: 'remote' as const, name: 'studio', instance_id: 'studio', canonical_origin: studio.url };
const onRemote = (status: 'remote_connected' | 'remote_unreachable', instances: Instance[], current: Instance | null = studio) =>
  base(instances, { connection: { status, committed, pending: null }, current_instance: current });
const dotLabel = (id: string) => document.querySelector(`[data-instance-id="${id}"] [data-status-indicator]`)?.getAttribute('aria-label') ?? null;
const rowText = (id: string) => document.querySelector(`[data-instance-id="${id}"]`)!.textContent!;

it('shows the last reported versions beside names across availability and ownership', () => {
  const shared = item('team', false, { relationship: 'shared', owner_email: 'long-shared-owner@example.com', version: '3.2.15rc42' });
  view(base([item('local', true, { version: '3.2.15-rc.45' }), item('studio', true, { version: 'v3.2.15rc44' }),
    item('weekend', false, { version: '3.2.14' }), shared, item('old-shell', false),
    item('null', false, { version: null }), item('blank', true, { version: '  ' }),
    item('unsafe', false, { version: '3.2.\u200b15' }), item('oversized', true, { version: '3'.repeat(81) }),
    item('wrong-type', true, { version: 42 as unknown as string }), item('source', true, { version: 'dev' }),
    item('clipped', false, { version: `${'3.2.15+'.padEnd(77, 'a')}...` })]));
  const chip = (id: string) => document.querySelector(`[data-instance-id="${id}"] [data-instance-version]`);
  for (const [id, expected] of [['local', 'v3.2.15rc45'], ['studio', 'v3.2.15rc44'], ['weekend', 'v3.2.14'], ['team', 'v3.2.15rc42'], ['source', 'dev'], ['clipped', `${'3.2.15+'.padEnd(77, 'a')}...`]]) {
    const label = chip(id)!;
    expect(label.textContent).toBe(expected);
    expect(label.className).toContain('bg-field');
    expect(label.previousElementSibling?.textContent).toBe(id === 'local' ? 'max' : id);
  }
  expect(rowText('team')).toContain(en.desktopAccount.offline);
  expect(rowText('team')).toContain(shared.owner_email);
  expect(chip('team')!.parentElement?.parentElement?.children[1].textContent).toContain(shared.owner_email);
  for (const id of ['old-shell', 'null', 'blank', 'unsafe', 'oversized', 'wrong-type']) expect(chip(id)).toBeNull();
});

it('shows the current remote version from the validated native identity even when unreachable', () => {
  const current = { ...studio, version: '3.2.15rc45' };
  view(onRemote('remote_unreachable', [current], current));
  expect(document.querySelector('[data-instance-id="studio"] [data-instance-version]')?.textContent).toBe('v3.2.15rc45');
  expect(rowText('studio')).toContain(en.desktopAccount.offline);
});

it('reads other rows from the catalog: green reachable, grey offline, gold only for the row being opened', () => {
  view(base([item('local', true), item('studio', true), item('weekend', false), item('team', true, { relationship: 'shared' }), item('lab', false, { relationship: 'shared' })]), { pendingId: 'studio' });
  expect(tone('studio')).toBe('connecting');
  expect(tone('weekend')).toBe('stopped');
  expect(tone('team')).toBe('running');
  expect(dotLabel('team')).toBe(en.desktopAccount.online);
  expect(tone('lab')).toBe('stopped');
  const opening = document.querySelector('[data-instance-id="studio"]')!;
  expect(opening.querySelector('[role="status"]')!.className).toContain('text-gold-ink');
  expect(opening.querySelector('svg.animate-spin')!.getAttribute('class')).toContain('text-gold-ink');
});

// Max 2026-11-19 09:26: the current row follows the connection, as the sidebar's bottom row does.
it.each([['listed', [item('local', false), studio]], ['unlisted', [studio]]] as const)(
  'draws the current local row green from the connection with this computer %s in the catalog', (_, instances) => {
    view(base([...instances]));
    expect(tone('local')).toBe('running');
    expect(dotLabel('local')).toBe(en.desktopClient.connected);
  });

it('draws the current row gold while switching, labelled as the bottom row is', () => {
  view(base([item('local', true), studio], { connection: { status: 'switching', committed: { kind: 'local', name: 'max', instance_id: null }, pending: committed } }), { pendingId: 'studio' });
  expect(tone('local')).toBe('connecting');
  expect(dotLabel('local')).toBe(en.desktopClient.connecting);
  expect(tone('studio')).toBe('connecting');
});

it.each([['unavailable', [item('local', false), studio]], ['unlisted', [studio]]] as const)(
  'leaves this computer among the other rows without a dot when the catalog has it %s, keeping it openable', (_, instances) => {
    view(onRemote('remote_connected', [...instances]));
    expect(tone('local')).toBeNull();
    const button = document.querySelector('[data-instance-id="local"] button') as HTMLButtonElement;
    expect(button.disabled).toBe(false);
    expect(button.textContent).not.toContain(en.desktopAccount.offline);
  });

it('greys an unreachable current remote', () => {
  view(onRemote('remote_unreachable', [item('local', true), studio]));
  expect(tone('studio')).toBe('stopped');
  expect(dotLabel('studio')).toBe(en.desktopClient.disconnected);
  expect(rowText('studio')).toContain(en.desktopAccount.offline);
});

it.each([
  ['dropped from the catalog', [item('local', true)], { ...studio, available: false }],
  ['reported unavailable by the catalog', [item('local', true), item('studio', false)], studio],
  ['without a native identity', [item('local', true)], null],
] as const)('keeps a connected current remote green and not offline when it is %s', (_, instances, current) => {
  view(onRemote('remote_connected', [...instances], current));
  expect(tone('studio')).toBe('running');
  expect(dotLabel('studio')).toBe(en.desktopClient.connected);
  expect(rowText('studio')).not.toContain(en.desktopAccount.offline);
  expect(screen.queryAllByRole('img', { name: en.desktopAccount.online }).filter((node) => node.closest('[data-instance-id="studio"]'))).toHaveLength(0);
  expect((document.querySelector('[data-instance-id="studio"] button') as HTMLButtonElement).disabled).toBe(false);
});

it('keeps a reachable row green after a failed open and announces each dot once', () => {
  view(base([item('local', true), item('studio', true)]), { failure: { instanceId: 'studio', message: 'Could not open' } });
  expect(tone('studio')).toBe('running');
  expect(screen.getAllByRole('img', { name: en.desktopAccount.online })).toHaveLength(1);
  expect(screen.getAllByRole('img', { name: en.desktopClient.connected })).toHaveLength(1);
  const local = document.querySelector('[data-instance-id="local"] button')!;
  expect(local.hasAttribute('aria-describedby')).toBe(false);
  expect(local.textContent).not.toContain(en.desktopClient.connected);
});

// ui/design: desktop/instances/instances-* and current-shared-*.
it.each(['local', 'remote'])('shows the signed-in account and signs out directly on %s', (connection) => {
  const onSignOut = vi.fn();
  const state = connection === 'remote' ? onRemote('remote_connected', [studio]) : base([studio]);
  view(state, { onSignOut });
  const card = screen.getByRole('region', { name: en.desktopAccount.accountTitle });
  expect(within(card).getByText(en.desktopAccount.currentAccount)).toBeTruthy();
  const email = within(card).getByText(state.account.identity!.email);
  expect(email.closest('button, a, [role="button"]')).toBeNull();
  fireEvent.click(email);
  expect(onSignOut).not.toHaveBeenCalled();
  expect(card.querySelector('.lucide-chevron-right')).toBeNull();
  expect(within(card).getAllByRole('button')).toHaveLength(1);
  fireEvent.click(within(card).getByRole('button', { name: en.desktopClient.signOut }));
  expect(onSignOut).toHaveBeenCalledOnce();
});

it.each([{ busy: true }, { pendingId: 'studio' }])('keeps inline sign-out disabled while an instance action is pending: %j', (extra) => {
  const onSignOut = vi.fn();
  view(base([studio]), { ...extra, onSignOut });
  const button = screen.getByRole('button', { name: en.desktopClient.signOut });
  expect(button.hasAttribute('disabled')).toBe(true);
  fireEvent.click(button);
  expect(onSignOut).not.toHaveBeenCalled();
});

it('shows Opening, gold dot, spinner and mask on This device when pendingId is local', () => {
  view(onRemote('remote_unreachable', [studio]), { pendingId: 'local' });
  expect(tone('local')).toBe('connecting');
  const localRow = document.querySelector('[data-instance-id="local"]')!;
  expect(localRow.querySelector('[role="status"]')!.textContent).toBe(en.desktopAccount.opening);
  expect(localRow.querySelector('svg.animate-spin')!.getAttribute('class')).toContain('text-gold-ink');
  expect(document.querySelector('[data-instance-mask]')).toBeTruthy();
  expect(document.querySelector('[data-instance-list]')!.getAttribute('aria-busy')).toBe('true');
  expect(screen.getByRole('button', { name: en.desktopAccount.backLocal }).hasAttribute('disabled')).toBe(true);
});

it('keeps Back to this device enabled while another remote instance is pending', () => {
  view(onRemote('remote_unreachable', [studio]), { pendingId: 'studio' });
  expect(screen.getByRole('button', { name: en.desktopAccount.backLocal }).hasAttribute('disabled')).toBe(false);
});

it('announces the native phase and makes recovery actions usable outside the busy list', () => {
  const retry = vi.fn();
  const local = vi.fn();
  view(base([item('local', true), studio], {
    instance_switch: { instance_id: 'studio', name: 'Studio', phase: 'loading_workbench', slow: true, retryable: true, error_code: null },
  }), { pendingId: 'studio', busy: true, onRetrySwitch: retry, onLocal: local });
  const notice = screen.getByRole('status');
  expect(notice.textContent).toBe('Opening Studio is taking longer than usual.');
  expect(screen.getByText('Loading Workbench…')).toBeTruthy();
  const panel = notice.parentElement!;
  expect(panel.closest('[aria-busy="true"]')).toBeNull();
  fireEvent.click(within(panel).getByRole('button', { name: en.common.retry }));
  fireEvent.click(within(panel).getByRole('button', { name: en.desktopAccount.backLocal }));
  expect(retry).toHaveBeenCalledOnce();
  expect(local).toHaveBeenCalledOnce();
});

it('keeps Back available when the native switch has begun replacing the old view', () => {
  const local = vi.fn();
  view(base([item('local', true), studio], {
    instance_switch: { instance_id: 'studio', name: 'Studio', phase: 'loading_workbench', slow: true, retryable: false, error_code: null },
  }), { pendingId: 'studio', busy: true, onLocal: local });
  const panel = screen.getByRole('status').parentElement!;
  expect(within(panel).queryByRole('button', { name: en.common.retry })).toBeNull();
  fireEvent.click(within(panel).getByRole('button', { name: en.desktopAccount.backLocal }));
  expect(local).toHaveBeenCalledOnce();
});

it('reports a terminal deadline without leaving the instance list busy', () => {
  view(base([item('local', true), studio], {
    instance_switch: { instance_id: 'studio', name: 'Studio', phase: 'connecting', slow: true, retryable: true, error_code: 'instance_switch_timeout' },
  }));
  expect(screen.getByRole('alert').textContent).toBe('Could not open Studio in time.');
  expect(document.querySelector('[data-instance-list]')?.getAttribute('aria-busy')).toBe('false');
  expect(screen.getByRole('button', { name: en.desktopAccount.backLocal })).toBeTruthy();
});

it('mounts an alert distinct from progress and announces the upgrade instruction with the failure', () => {
  const progress = { instance_id: 'studio', name: 'Studio', phase: 'connecting', slow: false, retryable: true, error_code: null } as const;
  const update = view(base([studio], { instance_switch: progress }), { switchError: en.desktopAccount.errors.upgrade });
  const status = screen.getByRole('status');
  update(base([studio], { instance_switch: { ...progress, error_code: 'instance_upgrade_required' } }));
  const alert = screen.getByRole('alert');
  expect(alert).not.toBe(status);
  expect(within(alert).getByText('Could not open Studio.')).toBeTruthy();
  expect(within(alert).getByText(en.desktopAccount.errors.upgrade)).toBeTruthy();
});

it('retains the focused Back action when Retry starts a fresh verification', () => {
  const progress = { instance_id: 'studio', name: 'Studio', phase: 'loading_workbench', slow: true, retryable: true, retrying: false, error_code: null } as const;
  const retry = vi.fn();
  const update = view(base([studio], { instance_switch: progress }), { onRetrySwitch: retry, pendingId: 'studio', busy: true });
  const retryButton = screen.getByRole('button', { name: en.common.retry });
  const back = screen.getByRole('button', { name: en.desktopAccount.backLocal });
  retryButton.focus();
  fireEvent.click(retryButton);
  expect(retry).toHaveBeenCalledOnce();
  const verifying = { ...progress, phase: 'verifying', slow: false, retrying: true } as const;
  update(base([studio], { generation: 2, instance_switch: verifying }));
  expect(screen.getByRole('status').textContent).toBe('Verifying account access…');
  expect(screen.getByRole('button', { name: en.desktopAccount.backLocal })).toBe(back);
  expect(document.activeElement).toBe(back);
});
