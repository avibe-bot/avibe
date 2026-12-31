// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

import i18n from '@/i18n';
import { ApiProvider } from '@/context/ApiContext';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { ToastProvider } from '@/context/ToastProvider';
import { botDisplayName, type Bot } from '@/lib/bots';
import { ContextRewritePage } from './ContextRewritePage';
import { ContextRewriteSaveDialog } from './ContextRewriteSaveDialog';
import { ContextRewriteSessionPickerPage } from './ContextRewriteSessionPickerPage';
import { sessionDisplayTitle } from './sourceFilterSelection';
import type { ContextRewriteBlock } from './contextRewriteApi';
import { formatContextTokens } from './contextRewriteFormat';
import {
  addInsert,
  buildBackendChanges,
  classifySystemBlock,
  computeMeterChangeAt,
  EMPTY_EDIT_PLAN,
  isInsertFirstPosition,
  reconcilePlanAfterRefresh,
  resolveInsertAnchor,
  setPartEdit,
  toggleBlockDelete,
  validatePlan,
} from './contextRewritePlan';

const apiFetch = vi.hoisted(() => vi.fn());
const launchApp = vi.hoisted(() => vi.fn(async () => undefined));
const authState = vi.hoisted(() => ({ remote: false }));
const viewportState = vi.hoisted(() => ({ isDesktop: true }));
vi.mock('@/lib/apiFetch', () => ({ apiFetch }));
vi.mock('@/lib/useIsDesktop', () => ({ useIsDesktop: () => viewportState.isDesktop }));
vi.mock('@/apps/useAppLaunch', () => ({ useAppLaunch: () => launchApp }));
vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    remote: authState.remote,
    provisional: false,
    capabilities: { is_instance_owner: true },
  }),
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const SAMPLE_BLOCKS: ContextRewriteBlock[] = [
  {
    id: 'quick-replies-prompt',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'builtin',
    source_kind: null,
    label: '快捷回复',
    source_path: 'internal/builtin-rules/quick-replies.md',
    preview: 'Quick replies rule preview',
    chars: 120,
    estimated_tokens: 200,
  },
  {
    id: 'file:/Users/demo/project/AGENTS.md',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'person',
    source_kind: 'instruction_file',
    label: 'AGENTS.md',
    source_path: '/Users/demo/project/AGENTS.md',
    preview: 'Project guidelines',
    chars: 80,
    estimated_tokens: 150,
  },
  {
    id: 'skills-catalog',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'person',
    source_kind: 'skills_catalog',
    label: '可用技能列表',
    source_path: null,
    preview: '- ripgrep',
    chars: 60,
    estimated_tokens: 100,
  },
  {
    id: 'blk_u1',
    kind: 'user',
    editable: true,
    locked: false,
    preview: 'First user question',
    chars: 20,
    estimated_tokens: 50,
  },
  {
    id: 'blk_a1',
    kind: 'assistant',
    editable: true,
    locked: false,
    preview: 'Original assistant reply',
    chars: 24,
    estimated_tokens: 80,
  },
  {
    id: 'blk_u2',
    kind: 'user',
    editable: true,
    locked: false,
    preview: 'Second user question',
    chars: 20,
    estimated_tokens: 60,
  },
];

describe('contextRewritePlan pure logic', () => {
  const conv = SAMPLE_BLOCKS.filter((b) => b.kind !== 'system');

  it('classifies builtin and owned system blocks by source_kind', () => {
    expect(classifySystemBlock(SAMPLE_BLOCKS[0])).toBe('builtin');
    expect(classifySystemBlock(SAMPLE_BLOCKS[1])).toBe('agents_md');
    expect(classifySystemBlock(SAMPLE_BLOCKS[2])).toBe('skills');
    expect(
      classifySystemBlock({
        ...SAMPLE_BLOCKS[2],
        id: 'mcp-catalog',
        source_kind: 'mcp_catalog',
      }),
    ).toBe('mcp');
    expect(
      classifySystemBlock({
        ...SAMPLE_BLOCKS[2],
        id: 'agent-instructions',
        source_kind: 'agent_instructions',
      }),
    ).toBe('custom');
  });

  it('removes no-op edits, suppresses edits on deleted blocks, and resolves insert anchors', () => {
    let plan = setPartEdit(EMPTY_EDIT_PLAN, 'blk_a1', 0, 'Updated reply', 'Original assistant reply');
    expect(buildBackendChanges(conv, plan)).toEqual([
      { op: 'replace', id: 'blk_a1', part: 0, text: 'Updated reply' },
    ]);

    // Reverting to original removes the edit completely.
    const reverted = setPartEdit(plan, 'blk_a1', 0, 'Original assistant reply', 'Original assistant reply');
    expect(buildBackendChanges(conv, reverted)).toEqual([]);

    // Deleting a block suppresses its pending replace in serialized changes.
    plan = toggleBlockDelete(plan, 'blk_a1');
    expect(buildBackendChanges(conv, plan)).toEqual([{ op: 'delete', id: 'blk_a1' }]);

    // Inserting after middle block anchors before the next original block; tail anchors before null ONLY when no more pages remain.
    expect(resolveInsertAnchor(conv, false, EMPTY_EDIT_PLAN, 'blk_u1')).toEqual({
      known: true,
      before: 'blk_a1',
      afterInsertTempId: null,
    });
    expect(resolveInsertAnchor(conv, false, EMPTY_EDIT_PLAN, 'blk_u2')).toEqual({
      known: true,
      before: null,
      afterInsertTempId: null,
    });
    expect(resolveInsertAnchor(conv, true, EMPTY_EDIT_PLAN, 'blk_u2')).toEqual({
      known: false,
    });

    // Inserting twice after the same original block places the newer message immediately after it.
    let ordered = addInsert(EMPTY_EDIT_PLAN, { tempId: 'ins_1', before: 'blk_a1', role: 'user', text: 'First' }, null);
    ordered = addInsert(ordered, { tempId: 'ins_2', before: 'blk_a1', role: 'user', text: 'Second' }, null);
    ordered = addInsert(ordered, { tempId: 'ins_3', before: 'blk_a1', role: 'user', text: 'After second' }, 'ins_2');
    expect(ordered.inserts.map((item) => item.tempId)).toEqual(['ins_2', 'ins_3', 'ins_1']);
  });

  it('validates conversation structure and reconciles pending plan on refresh', () => {
    const allDeleted = toggleBlockDelete(toggleBlockDelete(toggleBlockDelete(EMPTY_EDIT_PLAN, 'blk_u1'), 'blk_a1'), 'blk_u2');
    expect(validatePlan(conv, allDeleted, false)).toBe('empty_conversation');

    const firstDeleted = toggleBlockDelete(EMPTY_EDIT_PLAN, 'blk_u1');
    expect(validatePlan(conv, firstDeleted, false)).toBe('first_must_be_user');
    expect(isInsertFirstPosition(conv, firstDeleted, 'blk_u1')).toBe(true);

    let plan = setPartEdit(EMPTY_EDIT_PLAN, 'blk_a1', 0, 'New text', 'Original assistant reply');
    plan = addInsert(plan, { tempId: 'ins_1', before: 'blk_u2', role: 'user', text: 'Inserted' });
    const reconciled = reconcilePlanAfterRefresh(plan, SAMPLE_BLOCKS.slice(0, -1));
    expect(reconciled.edits.blk_a1?.[0]).toBe('New text');
    expect(reconciled.inserts[0]?.before).toBeNull();
    expect(computeMeterChangeAt(450, conv, plan)).not.toBeNull();
  });
});

describe('ContextRewritePage & SessionPicker UI', () => {
  beforeEach(() => {
    apiFetch.mockReset();
    launchApp.mockReset();
    authState.remote = false;
  });

  afterEach(() => {
    cleanup();
  });

  const renderEditor = () =>
    render(
      <I18nextProvider i18n={i18n.cloneInstance({ lng: 'zh' })}>
        <ToastProvider>
          <ApiProvider>
            <MemoryRouter initialEntries={['/settings/experimental/source-filter/context/ses_demo']}>
              <Routes>
                <Route
                  path="/settings/experimental/source-filter/context/:sessionId"
                  element={<ContextRewritePage />}
                />
              </Routes>
            </MemoryRouter>
          </ApiProvider>
        </ToastProvider>
      </I18nextProvider>,
    );

  it('keeps system blocks read-only without leaking built-in paths, shows owned pointers, and respects dormant Save', async () => {
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/sessions/ses_demo') {
        return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          blocks: SAMPLE_BLOCKS,
          count: SAMPLE_BLOCKS.length,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { id: string };
        if (body.id === 'quick-replies-prompt') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: false,
            id: body.id,
            kind: 'system',
            text: 'Built-in quick reply instructions.',
          });
        }
        if (body.id === 'file:/Users/demo/project/AGENTS.md') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: false,
            id: body.id,
            kind: 'system',
            text: 'Project AGENTS.md body.',
          });
        }
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          id: body.id,
          kind: 'user',
          parts: [{ type: 'text', role: 'user', editable: true, text: 'First user question' }],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          tokens: 1200,
          cost_usd: 0.04,
          warnings: [],
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    await screen.findByText('竞品调研');

    // Expand built-in group and open built-in block: never shows file path.
    fireEvent.click(screen.getByRole('button', { name: /Avibe 内置规则/ }));
    fireEvent.click(await screen.findByText('快捷回复'));
    await screen.findByText('Built-in quick reply instructions.');
    expect(screen.queryByText(/internal\/builtin-rules\/quick-replies\.md/)).toBeNull();

    // Expand owned AGENTS.md group and verify read-only pointer with Copy path + Open file (desktop local), no edit textarea.
    fireEvent.click(screen.getByRole('button', { name: /说明文件 · AGENTS\.md/ }));
    fireEvent.click(await screen.findByText('Project guidelines'));
    await screen.findByText('Project AGENTS.md body.');
    expect(screen.getByText('复制路径')).toBeTruthy();
    expect(screen.getByText('打开文件')).toBeTruthy();
    expect(screen.getByText(/停下约半小时后/)).toBeTruthy();
    expect(screen.queryByRole('textbox', { name: '改后文字' })).toBeNull();

    // Edit a conversation block: Save stays dormant (disabled) and explains preview-only mode.
    fireEvent.click(screen.getByText('First user question'));
    const textarea = await screen.findByRole('textbox', { name: '改后文字' });
    fireEvent.change(textarea, { target: { value: 'Updated user question' } });

    await waitFor(() => {
      const trigger = document.querySelector('[data-context-save-trigger]') as HTMLButtonElement | null;
      expect(trigger?.disabled).toBe(true);
    });
    expect(screen.getByText(/保存功能尚未开放。现在可以查看上下文/)).toBeTruthy();
    expect(screen.getByText(/保存功能尚未开放，现在可以先试改/)).toBeTruthy();
    expect(screen.queryByText(/改完需点顶部「保存并生效」/)).toBeNull();
  });

  it('distinguishes global instruction files (next turn) from project files (~30 min / condensed) and formats token units and EN plurals', async () => {
    const globalFileBlock: ContextRewriteBlock = {
      id: 'file:/Users/demo/.avibe/AGENTS.md',
      kind: 'system',
      editable: false,
      locked: true,
      origin: 'person',
      source_kind: 'instruction_file',
      global_file: true,
      label: 'Global AGENTS.md',
      source_path: '/Users/demo/.avibe/AGENTS.md',
      preview: 'Global rules',
      chars: 60,
      estimated_tokens: 680,
    };
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sessions/ses_demo') return jsonResponse({ id: 'ses_demo', title: 'Research' });
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          blocks: [globalFileBlock],
          count: 1,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          id: globalFileBlock.id,
          kind: 'system',
          text: 'Global rules body.',
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    const zhI18n = i18n.cloneInstance({ lng: 'zh' });
    const enI18n = i18n.cloneInstance({ lng: 'en' });
    expect(formatContextTokens(680, zhI18n.t, 'zh')).toBe('约 680 token');
    expect(formatContextTokens(1800, zhI18n.t, 'zh')).toBe('约 1.8k token');
    expect(formatContextTokens(31_000, zhI18n.t, 'zh')).toBe('约 3.1 万 token');
    expect(formatContextTokens(680, enI18n.t, 'en')).toBe('~680 tokens');
    expect(formatContextTokens(1800, enI18n.t, 'en')).toBe('~1.8k tokens');
    expect(formatContextTokens(31_000, enI18n.t, 'en')).toBe('~31k tokens');
    expect(enI18n.t('settings.experimental.contextRewrite.pendingCount', { count: 1 })).toBe('1 change');
    expect(enI18n.t('settings.experimental.contextRewrite.pendingCount', { count: 3 })).toBe('3 changes');

    render(
      <I18nextProvider i18n={enI18n}>
        <ToastProvider>
          <ApiProvider>
            <MemoryRouter initialEntries={['/settings/experimental/source-filter/context/ses_demo']}>
              <Routes>
                <Route
                  path="/settings/experimental/source-filter/context/:sessionId"
                  element={<ContextRewritePage defaultSelectedId={globalFileBlock.id} />}
                />
              </Routes>
            </MemoryRouter>
          </ApiProvider>
        </ToastProvider>
      </I18nextProvider>,
    );

    await screen.findByText('Global rules body.');
    expect(screen.getByText('1 block · ~680 tokens')).toBeTruthy();
    expect(screen.getByText(/apply on the next turn/)).toBeTruthy();
  });

  it('hides Open file on remote browsers and keeps Copy path only for owned instruction files', async () => {
    authState.remote = true;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sessions/ses_demo') return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          blocks: SAMPLE_BLOCKS,
          count: SAMPLE_BLOCKS.length,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          id: 'file:/Users/demo/project/AGENTS.md',
          kind: 'system',
          text: 'Project AGENTS.md body.',
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    await screen.findByText('竞品调研');
    fireEvent.click(screen.getByRole('button', { name: /说明文件 · AGENTS\.md/ }));
    fireEvent.click(await screen.findByText('Project guidelines'));
    await screen.findByText('Project AGENTS.md body.');
    expect(screen.getByText('复制路径')).toBeTruthy();
    expect(screen.queryByText('打开文件')).toBeNull();
  });

  it('keeps canonical edits valid during search, resolves multi-page insert successors, and preserves page-2 edits on stale_head refresh', async () => {
    const page2Block: ContextRewriteBlock = {
      id: 'blk_a2_page2',
      kind: 'assistant',
      editable: true,
      locked: false,
      preview: 'Page two assistant reply',
      chars: 24,
      estimated_tokens: 90,
    };
    let headVersion = 'head_1';
    const previewPayloads: Array<Record<string, unknown>> = [];
    let savedBody: Record<string, unknown> | null = null;

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/sessions/ses_demo') return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { offset?: number; query?: string };
        if (body.query) {
          return jsonResponse({
            ok: true,
            base_head: headVersion,
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: true,
            blocks: [SAMPLE_BLOCKS[4]], // only blk_a1 (assistant) matches search
            count: 1,
            next_offset: null,
          });
        }
        if ((body.offset ?? 0) === 0) {
          return jsonResponse({
            ok: true,
            base_head: headVersion,
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: true,
            blocks: SAMPLE_BLOCKS,
            count: SAMPLE_BLOCKS.length + 1,
            next_offset: SAMPLE_BLOCKS.length,
          });
        }
        return jsonResponse({
          ok: true,
          base_head: headVersion,
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          blocks: [page2Block],
          count: SAMPLE_BLOCKS.length + 1,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { id: string };
        const text =
          body.id === 'blk_u1'
            ? 'First user question'
            : body.id === 'blk_u2'
              ? 'Second user question'
              : 'Page two assistant reply';
        return jsonResponse({
          ok: true,
          base_head: headVersion,
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          id: body.id,
          kind: body.id === 'blk_a2_page2' ? 'assistant' : 'user',
          parts: [{ type: 'text', role: body.id === 'blk_a2_page2' ? 'assistant' : 'user', editable: true, text }],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        previewPayloads.push(body);
        return jsonResponse({
          ok: true,
          base_head: headVersion,
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          tokens: 600,
          cost_usd: 0.02,
          warnings: [],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/save') {
        const body = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        if (body.base_head === 'head_1') {
          headVersion = 'head_2';
          return jsonResponse({ ok: false, code: 'stale_head' }, 409);
        }
        savedBody = body;
        return jsonResponse({
          ok: true,
          base_head: 'head_3',
          version_id: 'v2',
          context_seq: 9,
          saved_point_id: 'pt_auto',
          context_edited: true,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    // Edit blk_u1, then search for an assistant-only query: preview still includes blk_u1 and does NOT falsely fail first_must_be_user.
    const u1Box = await screen.findByRole('textbox', { name: '改后文字' });
    fireEvent.change(u1Box, { target: { value: 'Edited user one' } });
    const searchInput = screen.getByLabelText('搜索块内容');
    fireEvent.change(searchInput, { target: { value: 'Original assistant' } });
    await waitFor(() => {
      expect(screen.queryByText('Second user question')).toBeNull();
    });
    await waitFor(() => {
      expect(previewPayloads.some((p) => JSON.stringify(p.changes).includes('blk_u1'))).toBe(true);
    });
    expect(screen.queryByText('改写后的第一条对话消息必须是用户消息。')).toBeNull();

    // Clear search, select blk_u2 (last block on page 1 while page 2 exists), and click Insert after -> auto-loads page 2 and anchors before blk_a2_page2!
    fireEvent.change(searchInput, { target: { value: '' } });
    fireEvent.click(await screen.findByText('Second user question'));
    await screen.findByDisplayValue('Second user question');
    fireEvent.click(document.querySelector('[data-context-insert-after]') as HTMLButtonElement);
    const insertBox = await screen.findByRole('textbox', { name: '新增消息内容' });
    fireEvent.change(insertBox, { target: { value: 'Inserted before page two' } });
    fireEvent.click(document.querySelector('[data-context-insert-submit]') as HTMLButtonElement);

    // Edit page-2 block, hit stale_head on save, refresh -> page-2 edit AND insert anchor before blk_a2_page2 survive!
    await waitFor(() => expect(document.querySelector('[data-ctx-row="blk_a2_page2"]')).toBeTruthy());
    fireEvent.click(document.querySelector('[data-ctx-row="blk_a2_page2"]') as HTMLButtonElement);
    const p2Box = await screen.findByDisplayValue('Page two assistant reply');
    fireEvent.change(p2Box, { target: { value: 'Edited page two reply' } });

    fireEvent.click(document.querySelector('[data-context-save-trigger]') as HTMLButtonElement);
    fireEvent.click(document.querySelector('[data-context-save-confirm]') as HTMLButtonElement);
    await screen.findByText('会话有新内容，请刷新列表后再保存。');

    fireEvent.click(document.querySelector('[data-context-stale-refresh]') as HTMLButtonElement);
    await waitFor(() => expect(document.querySelector('[data-context-stale-strip]')).toBeNull());

    fireEvent.click(document.querySelector('[data-context-save-trigger]') as HTMLButtonElement);
    fireEvent.click(document.querySelector('[data-context-save-confirm]') as HTMLButtonElement);
    await waitFor(() => {
      expect(savedBody).toEqual({
        base_head: 'head_2',
        changes: [
          { op: 'replace', id: 'blk_u1', part: 0, text: 'Edited user one' },
          { op: 'replace', id: 'blk_a2_page2', part: 0, text: 'Edited page two reply' },
          { op: 'insert', before: 'blk_a2_page2', role: 'user', text: 'Inserted before page two' },
        ],
      });
    });
  });

  it('sends strict {base_head, changes} payload when save is enabled and preserves edits on stale_head refresh', async () => {
    let savedBody: Record<string, unknown> | null = null;
    let listCalls = 0;

    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/sessions/ses_demo') {
        return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        listCalls += 1;
        return jsonResponse({
          ok: true,
          base_head: listCalls === 1 ? 'head_1' : 'head_2',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          blocks: SAMPLE_BLOCKS,
          count: SAMPLE_BLOCKS.length,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          id: 'blk_u1',
          kind: 'user',
          parts: [{ type: 'text', role: 'user', editable: true, text: 'First user question' }],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          tokens: 500,
          cost_usd: 0.02,
          warnings: [],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/save') {
        savedBody = JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>;
        if (savedBody.base_head === 'head_1') {
          return jsonResponse({ ok: false, code: 'stale_head' }, 409);
        }
        return jsonResponse({
          ok: true,
          base_head: 'head_3',
          version_id: 'v2',
          context_seq: 12,
          saved_point_id: 'pt_auto',
          context_edited: true,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    const textarea = await screen.findByRole('textbox', { name: '改后文字' });
    fireEvent.change(textarea, { target: { value: 'Edited question' } });

    // First save hits stale_head -> stale strip appears, unsaved edit stays intact.
    fireEvent.click(document.querySelector('[data-context-save-trigger]') as HTMLButtonElement);
    fireEvent.click(await screen.findByRole('button', { name: '保存并生效' }));
    await screen.findByText('会话有新内容，请刷新列表后再保存。');

    // Refresh reconciles head_2 and keeps our pending edit, then Save succeeds with exact payload.
    fireEvent.click(document.querySelector('[data-context-stale-refresh]') as HTMLButtonElement);
    await waitFor(() => expect(document.querySelector('[data-context-stale-strip]')).toBeNull());

    fireEvent.click(document.querySelector('[data-context-save-trigger]') as HTMLButtonElement);
    fireEvent.click(document.querySelector('[data-context-save-confirm]') as HTMLButtonElement);

    await waitFor(() => {
      expect(savedBody).toEqual({
        base_head: 'head_2',
        changes: [{ op: 'replace', id: 'blk_u1', part: 0, text: 'Edited question' }],
      });
    });
  });

  it('lists active sessions in the picker, disables running rows, and marks edited sessions', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/context-rewrite') {
        return jsonResponse({ enabled: true });
      }
      if (path.startsWith('/api/settings/experimental/source-filter/sessions')) {
        return jsonResponse({
          sessions: [
            {
              id: 'ses_idle',
              title: '竞品调研',
              backend: 'vibey',
              agent_name: 'vibey',
              kind: 'project',
              scope_id: 'avibe::project::p1',
              scope_label: '调研项目',
              platform: 'avibe',
              last_active_at: '2026-12-13T10:00:00Z',
              visibility: 'foreground',
              status: 'active',
              agent_status: 'idle',
              context_edited: true,
              selectable: true,
              inactive_reason: null,
            },
            {
              id: 'ses_busy',
              title: '运行中的会话',
              backend: 'vibey',
              agent_name: 'vibey',
              kind: 'project',
              scope_id: 'avibe::project::p1',
              scope_label: '调研项目',
              platform: 'avibe',
              last_active_at: '2026-12-13T10:05:00Z',
              visibility: 'foreground',
              status: 'active',
              agent_status: 'running',
              selectable: true,
              inactive_reason: null,
            },
          ],
          next_page: null,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    render(
      <I18nextProvider i18n={i18n.cloneInstance({ lng: 'zh' })}>
        <MemoryRouter initialEntries={['/settings/experimental/source-filter/context']}>
          <ContextRewriteSessionPickerPage />
        </MemoryRouter>
      </I18nextProvider>,
    );

    await screen.findByText('竞品调研');
    await screen.findByText('上下文已编辑');
    const idleBtn = document.querySelector('[data-context-session-row="ses_idle"]') as HTMLButtonElement;
    const busyBtn = document.querySelector('[data-context-session-row="ses_busy"]') as HTMLButtonElement;
    expect(idleBtn.disabled).toBe(false);
    expect(busyBtn.disabled).toBe(true);
    await screen.findByText('运行中，暂不能改');
  });

  it('labels backend tool_result parts as tool result rather than assistant text', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sessions/ses_demo') {
        return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          blocks: [
            {
              id: 'blk_tp1',
              kind: 'tool',
              locked: false,
              editable: true,
              preview: 'search_web',
              chars: 180,
              estimated_tokens: 450,
              tools: ['search_web'],
              edited: false,
            },
          ],
          count: 1,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: false,
          id: 'blk_tp1',
          kind: 'tool',
          parts: [
            { type: 'call', name: 'search_web', arguments: { q: 'test' } },
            { type: 'text', role: 'tool_result', editable: true, text: 'Raw search output' },
          ],
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    await screen.findByText('工具返回结果（可编辑）');
    expect(screen.queryByText('伴随文字（可编辑）')).toBeNull();
  });

  it('supports phone sheets, row ⋯ menu, and dismissing a failed detail sheet without losing edits', async () => {
    viewportState.isDesktop = false;

    try {
      apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
        if (path === '/api/sessions/ses_demo') {
          return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/list') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: false,
            blocks: [
              {
                id: 'blk_u1',
                kind: 'user',
                locked: false,
                editable: true,
                preview: 'First user question',
                chars: 20,
                estimated_tokens: 120,
                edited: false,
              },
              {
                id: 'blk_u2',
                kind: 'user',
                locked: false,
                editable: true,
                preview: 'Second user question',
                chars: 21,
                estimated_tokens: 140,
                edited: false,
              },
            ],
            count: 2,
            next_offset: null,
          });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
          const body = JSON.parse(String(init?.body ?? '{}')) as { id?: string };
          if (body.id === 'blk_u1') {
            return jsonResponse({
              ok: true,
              base_head: 'head_1',
              version_id: 'v1',
              restore_points_enabled: true,
              save_enabled: false,
              id: 'blk_u1',
              kind: 'user',
              parts: [{ type: 'text', role: 'user', editable: true, text: 'First user question' }],
            });
          }
          return jsonResponse({ ok: false, code: 'block_not_found' }, 404);
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: false,
            tokens: 810,
            cost_usd: 0.02,
            warnings: [],
          });
        }
        return jsonResponse({ ok: false, code: 'not_found' }, 404);
      });

      renderEditor();
      // Edit blk_u1 in the phone bottom sheet, then dismiss via close button.
      fireEvent.click(await screen.findByText('First user question'));
      const textarea = await screen.findByRole('textbox', { name: '改后文字' });
      fireEvent.change(textarea, { target: { value: 'Edited first question' } });
      fireEvent.click(screen.getByRole('button', { name: '关闭' }));

      // Open blk_u2 whose detail fails -> error sheet can be closed without losing edits.
      fireEvent.click(await screen.findByText('Second user question'));
      await screen.findByText('上下文改写服务暂时不可用，请稍后重试。');
      fireEvent.click(screen.getByRole('button', { name: '关闭' }));

      await screen.findByText('Edited first question');
      expect(document.querySelector('[data-context-phone-save-bar]')).not.toBeNull();

      // Open ⋯ row menu on blk_u2 and mark it deleted.
      const menuBtn = document.querySelector('[data-context-row-menu="blk_u2"]') as HTMLButtonElement;
      expect(menuBtn.getAttribute('aria-label')).toBe('更多操作');
      fireEvent.click(menuBtn);
      fireEvent.click(await screen.findByRole('button', { name: '删除这块' }));
      await screen.findByText('2 处修改');
    } finally {
      viewportState.isDesktop = true;
    }
  });

  it('keeps the phone edit sheet and pinned Save bar above the soft keyboard when visualViewport shrinks', async () => {
    viewportState.isDesktop = false;
    const prevInnerHeight = window.innerHeight;
    const prevVisualViewport = window.visualViewport;
    const prevMatchMedia = window.matchMedia;
    const listeners: Record<string, Set<() => void>> = { resize: new Set(), scroll: new Set() };
    const mockVV = {
      width: 390,
      height: 844,
      offsetTop: 0,
      offsetLeft: 0,
      scale: 1,
      addEventListener: (type: string, cb: () => void) => listeners[type]?.add(cb),
      removeEventListener: (type: string, cb: () => void) => listeners[type]?.delete(cb),
    };
    Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: 844 });
    Object.defineProperty(window, 'visualViewport', { configurable: true, writable: true, value: mockVV });
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: vi.fn().mockImplementation((query: string) => ({
        matches: query.includes('max-width'),
        media: query,
        onchange: null,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
        dispatchEvent: vi.fn(),
      })),
    });

    try {
      apiFetch.mockImplementation(async (path: string) => {
        if (path === '/api/sessions/ses_demo') {
          return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/list') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: true,
            blocks: [
              {
                id: 'blk_u1',
                kind: 'user',
                locked: false,
                editable: true,
                preview: 'First user question',
                chars: 20,
                estimated_tokens: 120,
              },
            ],
            count: 1,
            next_offset: null,
          });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: true,
            id: 'blk_u1',
            kind: 'user',
            parts: [{ type: 'text', role: 'user', editable: true, text: 'First user question' }],
          });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: true,
            tokens: 120,
            cost_usd: 0.01,
            warnings: [],
          });
        }
        return jsonResponse({ ok: false, code: 'not_found' }, 404);
      });

      renderEditor();
      fireEvent.click(await screen.findByText('First user question'));
      const textarea = await screen.findByRole('textbox', { name: '改后文字' });
      fireEvent.change(textarea, { target: { value: 'Edited while keyboard up' } });

      // Simulate iOS Safari soft keyboard raising (visualViewport shrinks from 844 -> 460).
      mockVV.height = 460;
      listeners.resize.forEach((cb) => cb());

      await waitFor(() => {
        const sheet = document.querySelector('[data-context-phone-sheet]') as HTMLElement | null;
        expect(sheet).not.toBeNull();
        expect(sheet?.style.bottom).toBe('384px');
        expect(sheet?.style.maxHeight).toBe('444px');
      });

      const pageRoot = document.querySelector('[data-context-rewrite-page]') as HTMLElement;
      expect(pageRoot.style.height).toBe('460px');
      expect(document.querySelector('[data-context-phone-save-bar]')).not.toBeNull();
      expect(document.querySelector('[data-context-save-trigger]')).not.toBeNull();

      // Closing the sheet while the viewport is still shrunk keeps 保存并生效 reachable inside 460px.
      fireEvent.click(screen.getByRole('button', { name: '关闭' }));
      expect(screen.getByRole('button', { name: '保存并生效' })).not.toBeNull();
      expect(pageRoot.style.height).toBe('460px');
      // Phone branch keeps the settings glow directly on its non-scrolling pane (already scroll-attached).
      expect(pageRoot.className.split(/\s+/)).toContain('page-glow-settings');
      expect(pageRoot.querySelector('[data-context-rewrite-glow]')).toBeNull();

      // Dismiss keyboard -> visualViewport restores to 844 -> inline overrides clear cleanly.
      mockVV.height = 844;
      listeners.resize.forEach((cb) => cb());
      await waitFor(() => {
        expect(pageRoot.style.height).toBe('');
      });
    } finally {
      viewportState.isDesktop = true;
      Object.defineProperty(window, 'innerHeight', { configurable: true, writable: true, value: prevInnerHeight });
      Object.defineProperty(window, 'visualViewport', { configurable: true, writable: true, value: prevVisualViewport });
      Object.defineProperty(window, 'matchMedia', { configurable: true, writable: true, value: prevMatchMedia });
    }
  });

  it.each([
    {
      name: 'restore points off (save_enabled=false): shows needs-restore-points with link, never dormant note',
      restorePointsEnabled: false,
      saveEnabled: false,
      expectNeedsPoints: true,
      expectDormant: false,
      expectActiveHint: false,
    },
    {
      name: 'restore points on + save not released: shows dormant note and hint, never needs-restore-points',
      restorePointsEnabled: true,
      saveEnabled: false,
      expectNeedsPoints: false,
      expectDormant: true,
      expectActiveHint: false,
    },
    {
      name: 'both restore points and save on: shows active save hints, never dormant or needs-restore-points',
      restorePointsEnabled: true,
      saveEnabled: true,
      expectNeedsPoints: false,
      expectDormant: false,
      expectActiveHint: true,
    },
  ])(
    'separates restore-points-off from unreleased save across desktop, phone, and confirm dialog ($name)',
    async ({ restorePointsEnabled, saveEnabled, expectNeedsPoints, expectDormant, expectActiveHint }) => {
      const mockApi = async (path: string) => {
        if (path === '/api/sessions/ses_demo') return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
        if (path === '/api/sessions/ses_demo/context-rewrite/list') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: restorePointsEnabled,
            save_enabled: saveEnabled,
            blocks: [SAMPLE_BLOCKS[3]],
            count: 1,
            next_offset: null,
          });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: restorePointsEnabled,
            save_enabled: saveEnabled,
            id: 'blk_u1',
            kind: 'user',
            parts: [{ type: 'text', role: 'user', editable: true, text: 'First user question' }],
          });
        }
        if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: restorePointsEnabled,
            save_enabled: saveEnabled,
            tokens: 400,
            cost_usd: 0.01,
            warnings: [],
          });
        }
        return jsonResponse({ ok: false, code: 'not_found' }, 404);
      };

      // 1. Desktop (idle + pending edit)
      viewportState.isDesktop = true;
      apiFetch.mockImplementation(mockApi);
      renderEditor();
      const desktopBox = await screen.findByRole('textbox', { name: '改后文字' });
      if (expectNeedsPoints) {
        expect(screen.getByText(/保存改写前需要先开启「存档点」/)).toBeTruthy();
        expect(screen.getByRole('link', { name: '前往「设置 › 实验性」开启' })).toBeTruthy();
        expect(screen.getByText(/保存前请先在「设置 › 实验性」开启「存档点」/)).toBeTruthy();
        expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
      } else if (expectDormant) {
        expect(screen.getByText(/保存功能尚未开放。点选任意块查看/)).toBeTruthy();
        expect(screen.getByText(/保存功能尚未开放，现在可以先试改/)).toBeTruthy();
        expect(screen.queryByText(/保存改写前需要先开启「存档点」/)).toBeNull();
      } else {
        expect(screen.getByText(/改完需点顶部「保存并生效」/)).toBeTruthy();
        expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
        expect(screen.queryByText(/保存改写前需要先开启「存档点」/)).toBeNull();
      }

      fireEvent.change(desktopBox, { target: { value: 'Edited desktop question' } });
      await waitFor(() => {
        const trigger = document.querySelector('[data-context-save-trigger]') as HTMLButtonElement | null;
        expect(trigger?.disabled).toBe(!expectActiveHint);
      });
      if (expectDormant) {
        expect(document.querySelector('[data-context-dormant-note]')).not.toBeNull();
      } else {
        expect(document.querySelector('[data-context-dormant-note]')).toBeNull();
        expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
      }
      cleanup();

      // 2. Phone (idle + edit sheet + pinned save bar)
      viewportState.isDesktop = false;
      try {
        apiFetch.mockImplementation(mockApi);
        renderEditor();
        const rowBtn = await screen.findByText('First user question');
        if (expectDormant) {
          expect(screen.getByText(/保存功能尚未开放。现在可以查看上下文/)).toBeTruthy();
        } else {
          expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
        }
        fireEvent.click(rowBtn);
        const phoneBox = await screen.findByRole('textbox', { name: '改后文字' });
        if (expectNeedsPoints) {
          expect(screen.getByText(/保存前请先在「设置 › 实验性」开启「存档点」/)).toBeTruthy();
          expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
        } else if (expectDormant) {
          expect(screen.getByText(/保存功能尚未开放，现在可以先试改/)).toBeTruthy();
        } else {
          expect(screen.getByText(/改完需点「保存并生效」/)).toBeTruthy();
        }
        fireEvent.change(phoneBox, { target: { value: 'Edited phone question' } });
        fireEvent.click(screen.getByRole('button', { name: '关闭' }));
        const saveBar = document.querySelector('[data-context-phone-save-bar]') as HTMLElement;
        expect(saveBar).not.toBeNull();
        if (expectNeedsPoints) {
          expect(saveBar.textContent).toContain('保存改写前需要先开启「存档点」');
          expect(saveBar.textContent).toContain('前往「设置 › 实验性」开启');
          expect(saveBar.textContent).not.toContain('保存功能尚未开放');
        } else if (expectDormant) {
          expect(saveBar.textContent).toContain('保存功能尚未开放');
          expect(saveBar.textContent).not.toContain('保存改写前需要先开启「存档点」');
        } else {
          expect(saveBar.textContent).not.toContain('保存功能尚未开放');
          expect(saveBar.textContent).not.toContain('保存改写前需要先开启「存档点」');
        }
      } finally {
        viewportState.isDesktop = true;
        cleanup();
      }

      // 3. Confirm dialog
      render(
        <I18nextProvider i18n={i18n.cloneInstance({ lng: 'zh' })}>
          <MemoryRouter>
            <ContextRewriteSaveDialog
              open
              onOpenChange={() => undefined}
              items={[{ id: 'blk_u1', kind: 'user', change: 'edited', preview: 'Edited' }]}
              costLine="改动位置之后的约 400 token，下一轮要重新读，约多花 $0.01。"
              warnings={[]}
              restorePointsEnabled={restorePointsEnabled}
              saveEnabled={saveEnabled}
              saving={false}
              errorMessage={null}
              onConfirm={() => undefined}
            />
          </MemoryRouter>
        </I18nextProvider>,
      );
      const confirmBtn = document.querySelector('[data-context-save-confirm]') as HTMLButtonElement;
      expect(confirmBtn.disabled).toBe(!expectActiveHint);
      if (expectNeedsPoints) {
        expect(screen.getByText(/保存改写前需要先开启「存档点」/)).toBeTruthy();
        expect(screen.getByRole('link', { name: '前往「设置 › 实验性」开启' })).toBeTruthy();
        expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
      } else if (expectDormant) {
        expect(screen.getByText(/保存功能尚未开放/)).toBeTruthy();
        expect(screen.queryByText(/保存改写前需要先开启「存档点」/)).toBeNull();
      } else {
        expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
        expect(screen.queryByText(/保存改写前需要先开启「存档点」/)).toBeNull();
      }
    },
  );

  it('clears both capability bits, drops the auto-point promise, disables confirm, and shows the settings link after a live needs_restore_points save error', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/sessions/ses_demo') return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          blocks: [SAMPLE_BLOCKS[3]],
          count: 1,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          id: 'blk_u1',
          kind: 'user',
          parts: [{ type: 'text', role: 'user', editable: true, text: 'First user question' }],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/preview-edit') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          tokens: 400,
          cost_usd: 0.01,
          warnings: [],
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/save') {
        return jsonResponse({ ok: false, code: 'needs_restore_points' }, 409);
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    const box = await screen.findByRole('textbox', { name: '改后文字' });
    fireEvent.change(box, { target: { value: 'Updated before toggle flipped off' } });

    await waitFor(() => {
      const trigger = document.querySelector('[data-context-save-trigger]') as HTMLButtonElement | null;
      expect(trigger?.disabled).toBe(false);
    });
    fireEvent.click(document.querySelector('[data-context-save-trigger]') as HTMLButtonElement);
    await screen.findByText(/会先自动存一个存档点/);

    // Submit save -> backend returns live needs_restore_points (restore points turned off in another tab).
    fireEvent.click(document.querySelector('[data-context-save-confirm]') as HTMLButtonElement);

    await waitFor(() => {
      expect(screen.queryByText(/会先自动存一个存档点/)).toBeNull();
    });
    const dialog = document.querySelector('[data-context-save-dialog]') as HTMLElement;
    expect(dialog).not.toBeNull();
    expect(dialog.textContent).toContain('保存改写前需要先开启「存档点」');
    expect(dialog.textContent).toContain('前往「设置 › 实验性」开启');
    expect(dialog.textContent).not.toContain('保存功能尚未开放');
    expect((document.querySelector('[data-context-save-confirm]') as HTMLButtonElement).disabled).toBe(true);
    expect((document.querySelector('[data-context-save-trigger]') as HTMLButtonElement).disabled).toBe(true);
  });

  it('refreshes restore_points_enabled and save_enabled capabilities when loading block detail', async () => {
    let detailCaps = { restore_points_enabled: true, save_enabled: true };
    apiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === '/api/sessions/ses_demo') return jsonResponse({ id: 'ses_demo', title: '竞品调研' });
      if (path === '/api/sessions/ses_demo/context-rewrite/list') {
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          restore_points_enabled: true,
          save_enabled: true,
          blocks: [SAMPLE_BLOCKS[3], SAMPLE_BLOCKS[4]],
          count: 2,
          next_offset: null,
        });
      }
      if (path === '/api/sessions/ses_demo/context-rewrite/detail') {
        const body = JSON.parse(String(init?.body ?? '{}')) as { id?: string };
        return jsonResponse({
          ok: true,
          base_head: 'head_1',
          version_id: 'v1',
          ...detailCaps,
          id: body.id ?? 'blk_u1',
          kind: body.id === 'blk_a1' ? 'assistant' : 'user',
          parts: [
            {
              type: 'text',
              role: body.id === 'blk_a1' ? 'assistant' : 'user',
              editable: true,
              text: body.id === 'blk_a1' ? 'Original assistant reply' : 'First user question',
            },
          ],
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });

    renderEditor();
    await screen.findByDisplayValue('First user question');
    expect(screen.getByText(/改完需点顶部「保存并生效」/)).toBeTruthy();

    // Capabilities change server-side before selecting another block -> detail refreshes them immediately.
    detailCaps = { restore_points_enabled: false, save_enabled: false };
    fireEvent.click(document.querySelector('[data-ctx-row="blk_a1"]') as HTMLButtonElement);
    await screen.findByDisplayValue('Original assistant reply');
    await screen.findByText(/保存改写前需要先开启「存档点」/);
    expect(screen.getByText(/保存前请先在「设置 › 实验性」开启「存档点」/)).toBeTruthy();
    expect(screen.queryByText(/保存功能尚未开放/)).toBeNull();
  });

  it('resolves Bot conversation display name, titled session, and untitled fallback in editor, picker, and scope helper', async () => {
    const mainBot: Bot = {
      handle: 'main',
      display_name: '奶酪包',
      role: 'Main Bot',
      avatar: { kind: 'mascot' },
      agent_name: 'main',
      session_id: 'ses_main',
      builtin: true,
      hide_details: true,
    };
    const productBot: Bot = {
      handle: 'product',
      display_name: '产品伙伴',
      role: 'Product Bot',
      avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
      agent_name: 'product',
      session_id: 'ses_product',
      builtin: false,
      hide_details: true,
    };
    const bySession = new Map<string, Bot>([
      [mainBot.session_id, mainBot],
      [productBot.session_id, productBot],
    ]);
    const botsValue: BotsState = {
      enabled: true,
      canManage: true,
      bots: [mainBot, productBot],
      loaded: true,
      listed: true,
      mainBot,
      limit: null,
      atLimit: false,
      statusBySession: {},
      botForSession: (sid) => (sid ? bySession.get(sid) : undefined),
      botForAgent: () => undefined,
      botForHandle: () => undefined,
      displayName: (bot) => botDisplayName(bot, '歪比'),
      afterWrite: async () => undefined,
      holdOrder: () => () => undefined,
      setHideDetails: async () => false,
      openProfile: () => undefined,
      profileRequest: null,
      closeProfile: () => undefined,
    };

    const mockSessionEditor = (sid: string, title: string) => {
      apiFetch.mockImplementation(async (path: string) => {
        if (path === `/api/sessions/${sid}`) return jsonResponse({ id: sid, title });
        if (path === `/api/sessions/${sid}/context-rewrite/list`) {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: false,
            blocks: [SAMPLE_BLOCKS[3]],
            count: 1,
            next_offset: null,
          });
        }
        if (path === `/api/sessions/${sid}/context-rewrite/detail`) {
          return jsonResponse({
            ok: true,
            base_head: 'head_1',
            version_id: 'v1',
            restore_points_enabled: true,
            save_enabled: false,
            id: 'blk_u1',
            kind: 'user',
            parts: [{ type: 'text', role: 'user', editable: true, text: 'Hello' }],
          });
        }
        return jsonResponse({ ok: false, code: 'not_found' }, 404);
      });
    };

    const renderWithBots = (path: string, element: React.ReactElement) =>
      render(
        <I18nextProvider i18n={i18n.cloneInstance({ lng: 'zh' })}>
          <ToastProvider>
            <ApiProvider>
              <BotsContext.Provider value={botsValue}>
                <MemoryRouter initialEntries={[path]}>
                  <Routes>
                    <Route path="/settings/experimental/source-filter/context/:sessionId" element={element} />
                    <Route path="/settings/experimental/source-filter/context" element={element} />
                  </Routes>
                </MemoryRouter>
              </BotsContext.Provider>
            </ApiProvider>
          </ToastProvider>
        </I18nextProvider>,
      );

    // 1. Main Bot permanent conversation (empty session title) -> Bot display name, never "#s_main".
    mockSessionEditor('ses_main', '');
    renderWithBots('/settings/experimental/source-filter/context/ses_main', <ContextRewritePage />);
    const botHeading = await screen.findByRole('heading', { level: 1 });
    expect(botHeading.textContent).toBe('奶酪包');
    expect(botHeading.textContent).not.toContain('#s_main');
    cleanup();

    // 2. Titled ordinary session -> session title.
    mockSessionEditor('ses_titled_01', '竞品调研');
    renderWithBots('/settings/experimental/source-filter/context/ses_titled_01', <ContextRewritePage />);
    await waitFor(() => {
      expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('竞品调研');
    });
    cleanup();

    // 3. Untitled ordinary session -> "#<last6>" fallback.
    mockSessionEditor('ses_untitled_42', '');
    renderWithBots('/settings/experimental/source-filter/context/ses_untitled_42', <ContextRewritePage />);
    await waitFor(() => {
      expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('#led_42');
    });
    cleanup();

    // 4. Context rewrite session picker shows Bot display name for ses_main with empty title.
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/settings/experimental/context-rewrite') return jsonResponse({ enabled: true });
      if (path.startsWith('/api/settings/experimental/source-filter/sessions')) {
        return jsonResponse({
          ok: true,
          sessions: [
            {
              id: 'ses_main',
              title: '',
              backend: 'vibey',
              agent_name: 'main',
              kind: 'bot',
              scope_id: 'avibe::bot::main',
              scope_label: null,
              platform: 'avibe',
              last_active_at: '2026-12-14T04:00:00Z',
              visibility: 'foreground',
              status: 'active',
              agent_status: 'idle',
              selectable: true,
              inactive_reason: null,
            },
          ],
          next_page: null,
        });
      }
      return jsonResponse({ ok: false, code: 'not_found' }, 404);
    });
    renderWithBots('/settings/experimental/source-filter/context', <ContextRewriteSessionPickerPage />);
    const pickerRow = await screen.findByText('奶酪包');
    expect(pickerRow).toBeTruthy();
    expect(screen.queryByText('#s_main')).toBeNull();

    // 5. Simple-mode scope helper resolves Bot display name when title is empty.
    const zhT = i18n.cloneInstance({ lng: 'zh' }).t;
    expect(
      sessionDisplayTitle(
        {
          id: 'ses_product',
          title: '',
          backend: 'vibey',
          agent_name: 'product',
          kind: 'bot',
          scope_id: 'avibe::bot::product',
          scope_label: null,
          platform: 'avibe',
          last_active_at: null,
          visibility: 'foreground',
          status: 'active',
          selectable: true,
          inactive_reason: null,
        },
        zhT,
        botsValue,
      ),
    ).toBe('产品伙伴');
  });

  it('paints the desktop context editor glow on a bottom-right viewport-sized backdrop layer', async () => {
    viewportState.isDesktop = true;
    const { container } = renderEditor();
    await waitFor(() => expect(container.querySelector('[data-context-rewrite-page]')).not.toBeNull());
    const pane = container.querySelector('[data-context-rewrite-page]') as HTMLElement;
    const glow = pane.querySelector('[data-context-rewrite-glow]') as HTMLElement | null;
    expect(pane.className.split(/\s+/)).toEqual(expect.arrayContaining(['relative', 'isolate', 'overflow-clip']));
    expect(pane.className.split(/\s+/)).not.toContain('page-glow-settings');
    expect(glow).not.toBeNull();
    expect(glow?.getAttribute('aria-hidden')).toBe('true');
    expect(glow?.className.split(/\s+/)).toEqual(expect.arrayContaining([
      'pointer-events-none',
      'absolute',
      'bottom-0',
      'right-0',
      '-z-10',
      'h-screen',
      'w-screen',
      'page-glow-settings',
    ]));
  });
});
