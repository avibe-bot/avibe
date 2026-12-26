/* @vitest-environment jsdom */

// Focused contract tests for Vibey Restore Points UI (PR 4-D):
// - Structured default label rendering in zh & en (manual, before edit, before return, nested target).
// - Dormant "Return here" gating: absent/false return_available renders manage-only list with NO return button.
// - Create, inline rename (including client-side validation), and delete with error preservation.
// - Dormant preview-return confirm modal (ticked default, unticked destructive warning, present_is_point no checkbox).
// - All backend error codes mapped to plain actionable sentences (limit, feature_off, busy, stale_head, unavailable).
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { RestorePointsPanel } from './RestorePointsPanel';
import { type RestorePointEntry } from './restorePointsApi';
import {
  formatRestorePointCostLine,
  formatRestorePointLabel,
  formatRestorePointRowName,
  formatRestorePointTime,
  mapRestorePointError,
} from './restorePointsFormat';

const { apiFetch } = vi.hoisted(() => ({ apiFetch: vi.fn() }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));

const jsonResponse = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

async function makeI18n(lng: 'zh' | 'en') {
  const i18n = createInstance();
  await i18n.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return i18n;
}

const FIXED_NOW = new Date(2026, 10, 1, 16, 0, 0).getTime();
const localIso = (dayOffset: number, hours: number, minutes: number) =>
  new Date(2026, 10, 1 + dayOffset, hours, minutes, 0).toISOString();

const SAMPLE_POINTS: RestorePointEntry[] = [
  {
    id: 'pt_current',
    label: null,
    created_at: localIso(0, 15, 42),
    kind: 'auto_before_edit',
    version_id: 'ver_1',
    tokens: 52_000,
    bytes: 400_000,
    current: true,
  },
  {
    id: 'pt_manual',
    label: null,
    created_at: localIso(-1, 23, 10),
    kind: 'manual',
    version_id: 'ver_2',
    tokens: 41_000,
    bytes: 320_000,
    current: false,
  },
  {
    id: 'pt_before_return',
    label: null,
    label_params: {
      target: {
        kind: 'manual',
        label: '调研初稿',
        created_at: localIso(-1, 20, 0),
      },
    },
    created_at: localIso(-1, 21, 40),
    kind: 'auto_before_return',
    version_id: 'ver_3',
    tokens: 48_000,
    bytes: 360_000,
    current: false,
  },
];

afterEach(() => {
  cleanup();
  apiFetch.mockReset();
});

describe('restorePointsFormat structured labels and errors', () => {
  it('formats manual, auto_before_edit, auto_before_return, and nested descriptors in zh and en', async () => {
    const zhI18n = await makeI18n('zh');
    const enI18n = await makeI18n('en');
    const tZh = zhI18n.t.bind(zhI18n);
    const tEn = enI18n.t.bind(enI18n);

    expect(formatRestorePointTime(localIso(0, 1, 52), 'zh', tZh, FIXED_NOW)).toBe('今天 01:52');
    expect(formatRestorePointTime(localIso(-1, 23, 10), 'zh', tZh, FIXED_NOW)).toBe('昨天 23:10');
    expect(formatRestorePointTime(localIso(0, 1, 52), 'en', tEn, FIXED_NOW)).toBe('Today 01:52');
    expect(formatRestorePointTime(localIso(-1, 23, 10), 'en', tEn, FIXED_NOW)).toBe('Yesterday 23:10');

    expect(
      formatRestorePointLabel(
        { kind: 'manual', label: null, created_at: localIso(0, 1, 52) },
        'zh',
        tZh,
        FIXED_NOW,
      ),
    ).toBe('手动 · 今天 01:52');
    expect(
      formatRestorePointLabel(
        { kind: 'manual', label: null, created_at: localIso(0, 1, 52) },
        'en',
        tEn,
        FIXED_NOW,
      ),
    ).toBe('Manual · Today 01:52');

    expect(
      formatRestorePointLabel(
        { kind: 'auto_before_edit', label: null, created_at: localIso(0, 1, 52) },
        'zh',
        tZh,
        FIXED_NOW,
      ),
    ).toBe('改写前 · 今天 01:52');
    expect(
      formatRestorePointLabel(
        { kind: 'auto_before_edit', label: null, created_at: localIso(0, 1, 52) },
        'en',
        tEn,
        FIXED_NOW,
      ),
    ).toBe('Before rewrite · Today 01:52');

    // Automatic before-return labels never nest target names or duplicate times,
    // including older stored entries that still carry `label_params.target`.
    expect(
      formatRestorePointLabel(
        {
          kind: 'auto_before_return',
          label: null,
          label_params: { target: { kind: 'manual', label: 'Draft 1', created_at: localIso(-1, 20, 0) } },
          created_at: localIso(-1, 21, 40),
        },
        'zh',
        tZh,
        FIXED_NOW,
      ),
    ).toBe('返回前 · 昨天 21:40');
    expect(
      formatRestorePointLabel(
        {
          kind: 'auto_before_return',
          label: null,
          label_params: { target: { kind: 'manual', label: 'Draft 1', created_at: localIso(-1, 20, 0) } },
          created_at: localIso(-1, 21, 40),
        },
        'en',
        tEn,
        FIXED_NOW,
      ),
    ).toBe('Before returning · Yesterday 21:40');

    // Row titles omit the timestamp (the timeline meta line shows `time · tokens`).
    expect(
      formatRestorePointRowName({ kind: 'manual', label: null, created_at: localIso(0, 1, 52) }, 'zh', tZh, FIXED_NOW),
    ).toBe('手动');
    expect(
      formatRestorePointRowName({ kind: 'manual', label: null, created_at: localIso(0, 1, 52) }, 'en', tEn, FIXED_NOW),
    ).toBe('Manual');
    expect(
      formatRestorePointRowName({ kind: 'auto_before_edit', label: null, created_at: localIso(0, 1, 52) }, 'zh', tZh, FIXED_NOW),
    ).toBe('改写前');
    expect(
      formatRestorePointRowName({ kind: 'auto_before_edit', label: null, created_at: localIso(0, 1, 52) }, 'en', tEn, FIXED_NOW),
    ).toBe('Before rewrite');
    expect(
      formatRestorePointRowName(
        {
          kind: 'auto_before_return',
          label: null,
          label_params: { target: { kind: 'manual', label: '调研初稿', created_at: localIso(-1, 20, 0) } },
          created_at: localIso(-1, 21, 40),
        },
        'zh',
        tZh,
        FIXED_NOW,
      ),
    ).toBe('返回前');
    expect(
      formatRestorePointRowName(
        { kind: 'auto_before_return', label: null, created_at: localIso(-1, 21, 40) },
        'zh',
        tZh,
        FIXED_NOW,
      ),
    ).toBe('返回前');
    expect(
      formatRestorePointRowName(
        {
          kind: 'auto_before_return',
          label: null,
          label_params: { target: { kind: 'manual', label: null, created_at: localIso(-1, 20, 0) } },
          created_at: localIso(-1, 21, 40),
        },
        'en',
        tEn,
        FIXED_NOW,
      ),
    ).toBe('Before returning');
    expect(
      formatRestorePointRowName({ kind: 'manual', label: '对比表定稿', created_at: localIso(0, 1, 52) }, 'zh', tZh, FIXED_NOW),
    ).toBe('对比表定稿');

    // Return-with-backup toast stays plain with no nested quotes or double timestamps.
    expect(tEn('chat.restorePoints.returnToastWithBackup', { target: 'Manual · Today 04:46' })).toBe(
      'Returned to "Manual · Today 04:46". The conversation before it is saved as a restore point.',
    );
    expect(tZh('chat.restorePoints.returnToastWithBackup', { target: '手动 · 今天 04:46' })).toBe(
      '已回到「手动 · 今天 04:46」。之前的对话已存为存档点。',
    );

    // Cost and token formatting in both zh and en (regression guard against 10x scaling).
    expect(formatRestorePointCostLine(52_000, 0.16, 'en', tEn)).toBe('Next turn will re-read ~52k tokens, adding about $0.16.');
    expect(formatRestorePointCostLine(4_100, null, 'en', tEn)).toBe('Next turn will re-read ~4.1k tokens.');
    expect(formatRestorePointCostLine(41_000, 0.12, 'zh', tZh)).toBe('下一轮要重新读约 4.1 万 token，约多花 $0.12。');
    expect(formatRestorePointCostLine(4_100, null, 'zh', tZh)).toBe('下一轮要重新读约 4.1k token。');
    expect(formatRestorePointCostLine(41_000, null, 'en', tEn)).toBe('Next turn will re-read ~41k tokens.');
    expect(mapRestorePointError('feature_off', tEn)).toContain('Settings › Experimental');

    // Actionable error sentences for every documented backend error code.
    for (const code of ['limit', 'feature_off', 'busy', 'stale_head', 'unavailable', 'archived', 'not_vibey', 'not_owner'] as const) {
      const zhMsg = mapRestorePointError(code, tZh);
      const enMsg = mapRestorePointError(code, tEn);
      expect(zhMsg).not.toBe(code);
      expect(zhMsg).not.toContain('_');
      expect(enMsg).not.toBe(code);
      expect(enMsg).not.toContain('_');
    }
  });
});

describe('RestorePointsPanel manage-only and dormant return flows', () => {
  it('renders NO return button when return_available is absent/false, and supports create, rename, delete, and limit error', async () => {
    const calls: string[] = [];
    let points = [...SAMPLE_POINTS];
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      calls.push(`${method} ${path}`);
      if (method === 'GET' && path === '/api/sessions/ses_1/restore-points') {
        // Deliberately omit return_available to verify absence defaults to false.
        return jsonResponse({ ok: true, points, present_is_point: true, busy_reason: null });
      }
      if (method === 'POST' && path === '/api/sessions/ses_1/restore-points') {
        return jsonResponse({ ok: false, code: 'limit' }, 409);
      }
      if (method === 'PATCH' && path === '/api/sessions/ses_1/restore-points/pt_manual') {
        const body = JSON.parse(String(init?.body)) as { label: string };
        points = points.map((p) => (p.id === 'pt_manual' ? { ...p, label: body.label } : p));
        return jsonResponse({ ok: true, point_id: 'pt_manual' });
      }
      if (method === 'DELETE' && path === '/api/sessions/ses_1/restore-points/pt_before_return') {
        points = points.filter((p) => p.id !== 'pt_before_return');
        return jsonResponse({ ok: true, point_id: 'pt_before_return' });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    const i18n = await makeI18n('zh');
    render(
      <I18nextProvider i18n={i18n}>
        <RestorePointsPanel
          variant="desktop"
          sessionId="ses_1"
          sessionTitle="竞品调研"
          onClose={() => undefined}
        />
      </I18nextProvider>,
    );

    await screen.findByText('当前');
    // Dormant contract: NO "回到这里" button rendered anywhere when return_available is false/absent.
    expect(screen.queryByRole('button', { name: '回到这里' })).toBeNull();
    // Scope note is visible and the 20-per-session rule lives behind the ⓘ InfoHint trigger.
    expect(screen.getByText(/只保存对话上下文/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /每个会话最多 20 个/ })).toBeTruthy();
    // Unnamed points show kind names without duplicating the 手动/自动 chip.
    expect(screen.queryByText('自动')).toBeNull();

    // Create hitting limit error surfaces actionable guidance to delete manual points.
    fireEvent.click(screen.getByTestId('restore-points-create'));
    const limitAlert = await screen.findByRole('alert');
    expect(limitAlert.textContent).toContain('20 个手动存档点');

    // Rename second point inline -> once named, its 手动 chip appears.
    const renameButtons = screen.getAllByRole('button', { name: '重命名' });
    fireEvent.click(renameButtons[1]);
    const input = screen.getByRole('textbox', { name: '存档点名称' });
    fireEvent.change(input, { target: { value: '里程碑一' } });
    fireEvent.click(screen.getByRole('button', { name: '保存' }));
    await screen.findByText('里程碑一');
    expect(screen.getAllByText('手动')).toHaveLength(1);

    // Delete third point via confirmation dialog.
    const deleteButtons = screen.getAllByRole('button', { name: '删除' });
    fireEvent.click(deleteButtons[2]);
    await screen.findByText(/删除「/);
    const confirmDeleteBtns = screen.getAllByRole('button', { name: '删除' });
    fireEvent.click(confirmDeleteBtns[confirmDeleteBtns.length - 1]);
    await waitFor(() => {
      expect(calls).toContain('DELETE /api/sessions/ses_1/restore-points/pt_before_return');
    });
  });

  it('shows dormant return confirmation with preview-return cost, ticked/unticked/present modes when return_available is true', async () => {
    const returnPayloads: Array<{ point_id: string; save_present: boolean }> = [];
    let previewPresent = false;
    let topicsForgotten: number | undefined;
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET';
      if (method === 'GET' && path === '/api/sessions/ses_1/restore-points') {
        return jsonResponse({
          ok: true,
          points: SAMPLE_POINTS,
          present_is_point: true,
          busy_reason: null,
          return_available: true,
        });
      }
      if (method === 'POST' && path === '/api/sessions/ses_1/restore-points/preview-return') {
        return jsonResponse({
          ok: true,
          present_is_point: previewPresent,
          busy_reason: null,
          messages_removed: 14,
          topics_forgotten: topicsForgotten,
          tokens: 41_000,
          cost_usd: 0.12,
        });
      }
      if (method === 'POST' && path === '/api/sessions/ses_1/restore-points/return') {
        const body = JSON.parse(String(init?.body)) as { point_id: string; save_present: boolean };
        returnPayloads.push(body);
        return jsonResponse({
          ok: true,
          point_id: body.point_id,
          saved_point_id: null,
          context_seq: 12,
          points: SAMPLE_POINTS,
          present_is_point: true,
          busy_reason: null,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    const onReturned = vi.fn();
    const i18n = await makeI18n('zh');
    render(
      <I18nextProvider i18n={i18n}>
        <RestorePointsPanel
          variant="desktop"
          sessionId="ses_1"
          sessionTitle="竞品调研"
          returnAvailable
          onClose={() => undefined}
          onReturned={onReturned}
        />
      </I18nextProvider>,
    );

    // Current point has NO return button; non-current points do.
    const returnBtn = await screen.findByTestId('restore-point-return-pt_manual');
    expect(screen.queryByTestId('restore-point-return-pt_current')).toBeNull();

    // Desktop hover/focus actions overlay the row rather than reserving flex width,
    // and meta lines stay single-line (whitespace-nowrap) on both current and non-current rows.
    for (const id of ['pt_current', 'pt_manual', 'pt_before_return']) {
      const meta = document.querySelector(`[data-rp-row-meta="${id}"]`) as HTMLElement;
      expect(meta.className).toContain('whitespace-nowrap');
      const actions = document.querySelector(`[data-rp-row-actions="${id}"]`) as HTMLElement;
      expect(actions.className).toContain('absolute');
      expect(actions.className).toContain('focus-within:opacity-100');
      expect(actions.className).toContain('group-hover:opacity-100');
    }

    // Open confirm modal: default ticked, shows preview counts & cost line.
    fireEvent.click(returnBtn);
    await screen.findByText(/这之后的 14 条消息会从对话里消失/);
    await screen.findByText(/下一轮要重新读约 4.1 万 token，约多花 \$0\.12/);
    const checkbox = screen.getByTestId('restore-point-autosave-toggle');
    expect(checkbox.getAttribute('aria-checked')).toBe('true');

    // Unticking switches aria-checked to false and submits save_present: false.
    fireEvent.click(checkbox);
    expect(checkbox.getAttribute('aria-checked')).toBe('false');
    fireEvent.click(screen.getByTestId('restore-point-confirm-return'));
    await waitFor(() => expect(returnPayloads).toHaveLength(1));
    expect(returnPayloads[0]).toEqual({ point_id: 'pt_manual', save_present: false });
    expect(onReturned).toHaveBeenCalledTimes(1);

    // A partner with topics: what leaves the main chat, and what is forgotten of the topics.
    topicsForgotten = 0;
    fireEvent.click(screen.getByTestId('restore-point-return-pt_before_return'));
    await screen.findByText(/这之后的 14 条消息会从主对话里消失/);
    expect(screen.queryByText(/话题里的消息都会留着/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    topicsForgotten = 2;
    fireEvent.click(screen.getByTestId('restore-point-return-pt_manual'));
    await screen.findByText('话题里的消息都会留着，但这之后在话题里聊的，竞品调研就不记得了。');
    expect(screen.getByText(/^不勾：主对话里.*竞品调研对话题里/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));

    // Re-open with present_is_point = true: checkbox is NOT shown; already-saved banner is shown.
    previewPresent = true;
    fireEvent.click(screen.getByTestId('restore-point-return-pt_before_return'));
    await screen.findByText('当前状态已经保存过，不会丢失。');
    expect(screen.queryByTestId('restore-point-autosave-toggle')).toBeNull();
  });

  it('reloads the list and clears cached busy_reason when a running turn finishes', async () => {
    let fetchCount = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sessions/ses_1/restore-points') {
        fetchCount += 1;
        return jsonResponse({
          ok: true,
          points: SAMPLE_POINTS,
          present_is_point: fetchCount > 1,
          busy_reason: fetchCount === 1 ? 'busy' : null,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    const i18n = await makeI18n('zh');
    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <RestorePointsPanel
          variant="desktop"
          sessionId="ses_1"
          sessionTitle="竞品调研"
          running
          onClose={() => undefined}
        />
      </I18nextProvider>,
    );

    await screen.findByText('这个会话正在运行。等这一轮结束再保存存档点。');
    expect((screen.getByTestId('restore-points-create') as HTMLButtonElement).disabled).toBe(true);
    expect(fetchCount).toBe(1);

    // Turn settles: running becomes false -> panel reloads automatically and re-enables save.
    rerender(
      <I18nextProvider i18n={i18n}>
        <RestorePointsPanel
          variant="desktop"
          sessionId="ses_1"
          sessionTitle="竞品调研"
          running={false}
          onClose={() => undefined}
        />
      </I18nextProvider>,
    );

    await waitFor(() => expect(fetchCount).toBe(2));
    await waitFor(() => {
      expect((screen.getByTestId('restore-points-create') as HTMLButtonElement).disabled).toBe(false);
    });
    expect(screen.queryByText('这个会话正在运行。等这一轮结束再保存存档点。')).toBeNull();
  });

  it('on phone, selects a row to show dormant Return here and opens ⋯ sheet for Rename and Delete', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sessions/ses_1/restore-points') {
        return jsonResponse({
          ok: true,
          points: SAMPLE_POINTS,
          present_is_point: true,
          busy_reason: null,
          return_available: true,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    const i18n = await makeI18n('zh');
    render(
      <I18nextProvider i18n={i18n}>
        <RestorePointsPanel
          variant="phone"
          sessionId="ses_1"
          sessionTitle="竞品调研"
          returnAvailable
          onClose={() => undefined}
        />
      </I18nextProvider>,
    );

    await screen.findByText('当前');
    // Before tapping a row, Return here is not rendered on phone.
    expect(screen.queryByTestId('restore-point-return-pt_manual')).toBeNull();

    // Tapping the row selects it and reveals the inline Return here button.
    fireEvent.click(document.querySelector('[data-rp-row-select="pt_manual"]') as HTMLButtonElement);
    expect(screen.getByTestId('restore-point-return-pt_manual')).toBeTruthy();

    // Tapping ⋯ opens the bottom-sheet menu with Rename and Delete.
    const menuBtn = document.querySelector('[data-rp-row-menu="pt_manual"]') as HTMLButtonElement;
    expect(menuBtn.getAttribute('aria-label')).toBe('更多操作');
    fireEvent.click(menuBtn);
    await screen.findByRole('button', { name: '重命名' });
    await screen.findByRole('button', { name: '删除' });
  });
});
