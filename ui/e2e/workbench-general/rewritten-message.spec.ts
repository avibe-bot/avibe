import { mkdirSync } from 'node:fs';
import { join } from 'node:path';

import { expect, test, type Page } from '../support/browserTest';
import { DESKTOP, NARROW, open, serveProduct, type Lang } from './support';

// E2E verification for revise-latest PR 1 (data, revision fence, row states,
// scroll stability, composer stability) plus phone screenshots of the built UI
// in zh/en and light/dark for visual comparison against the design frames.

const BOT_SESSION_ID = 'ses_pm_revise_fixture';
const SHOTS_DIR = process.env.REVISED_SHOTS_DIR || '';

type FixtureMessage = {
  id: string;
  scope_id: string | null;
  session_id: string;
  platform: string;
  author: 'user' | 'agent';
  type: 'user' | 'result';
  source: 'user' | 'agent';
  author_id: string | null;
  author_name: string | null;
  native_message_id: string | null;
  parent_native_message_id: string | null;
  text: string;
  edited?: boolean;
  content: Record<string, unknown>;
  metadata: Record<string, unknown>;
  created_at: string;
  updated_at: string;
  delivered_at: string | null;
  read_at: string | null;
  revision?: number;
  revised_at?: string | null;
  withdrawn?: boolean;
  seen_revision?: number | null;
};

function tText(lang: Lang, zh: string, en: string): string {
  return lang === 'zh' ? zh : en;
}

function makeMessage(
  id: string,
  author: 'user' | 'agent',
  text: string,
  createdAt: string,
  extra: Partial<FixtureMessage> = {},
): FixtureMessage {
  return {
    id,
    scope_id: 'scope_bot_pm',
    session_id: BOT_SESSION_ID,
    platform: 'avibe',
    author,
    type: author === 'user' ? 'user' : 'result',
    source: author,
    author_id: author === 'user' ? 'local' : null,
    author_name: author === 'agent' ? 'pm' : null,
    native_message_id: null,
    parent_native_message_id: null,
    text,
    content: {},
    metadata: {},
    created_at: createdAt,
    updated_at: createdAt,
    delivered_at: null,
    read_at: createdAt,
    ...extra,
  };
}

function localIso(year: number, monthIndex: number, day: number, hour: number, minute: number, second = 0): string {
  return new Date(year, monthIndex, day, hour, minute, second).toISOString();
}

async function serveReviseChat(
  page: Page,
  options: {
    lang: Lang;
    messages: FixtureMessage[];
    botDisplayName?: string;
    reviseLatest?: boolean;
    draft?: string;
  },
) {
  const { lang, botDisplayName, reviseLatest = true, draft = '' } = options;
  const state = { messages: options.messages.map((m) => ({ ...m })) };
  const displayName = botDisplayName ?? tText(lang, '产品经理', 'Product lead');

  // Stub clipboard (both native and fallback execCommand) and install a controllable SSE hub.
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: {
        writeText: async () => undefined,
        readText: async () => '',
        write: async () => undefined,
        read: async () => [],
      },
    });
    const origExecCommand = document.execCommand?.bind(document);
    document.execCommand = (cmd: string, ...args: unknown[]) => {
      if (cmd.toLowerCase() === 'copy' || cmd.toLowerCase() === 'cut') return true;
      return origExecCommand ? origExecCommand(cmd, ...(args as [boolean?, string?])) : false;
    };

    const streams = new Set<EventTarget>();
    class FixtureEvents extends EventTarget {
      readyState = 1;
      constructor() {
        super();
        streams.add(this);
        queueMicrotask(() => {
          this.dispatchEvent(new Event('open'));
        });
      }
      close() {
        streams.delete(this);
        this.readyState = 2;
      }
    }
    Object.defineProperty(window, 'EventSource', { configurable: true, value: FixtureEvents });
    (
      window as unknown as {
        __emitSse: (type: string, data: object) => void;
      }
    ).__emitSse = (type, data) => {
      for (const stream of streams) {
        stream.dispatchEvent(
          new MessageEvent(type, { data: JSON.stringify({ type, data }) }),
        );
      }
    };
  });

  const denied = await serveProduct(page, lang);

  const bot = {
    handle: 'pm',
    display_name: displayName,
    avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
    role: tText(lang, '需求池整理与优先级', 'Backlog and priorities'),
    agent_name: 'codex',
    session_id: BOT_SESSION_ID,
    builtin: false,
    hide_details: true,
  };
  const session = {
    id: BOT_SESSION_ID,
    scope_id: 'scope_bot_pm',
    project_id: null,
    title: displayName,
    agent_id: 'agt-codex',
    agent_name: 'codex',
    agent_backend: 'codex',
    agent_variant: null,
    model: 'gpt-6-astra',
    reasoning_effort: 'high',
    status: 'active',
    agent_status: 'idle',
    pinned: false,
    workdir: '/fixture/work',
    native_session_id: null,
    metadata: { kind: 'bot' },
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-22T07:00:00Z',
    last_active_at: '2026-12-22T07:00:00Z',
  };
  const turnState = {
    in_flight: false,
    foreground: 'idle',
    native_turn_started: false,
    pending_input_count: 0,
    background_activities: [],
    pending_activity_output_count: 0,
    connection: 'connected',
  };

  await page.route('**/api/session', (route) =>
    route.fulfill({
      json: {
        remote: false,
        authenticated: true,
        authorization_state: 'current',
        instance_kind: 'personal',
        instance_role: 'owner',
        author_id: 'local',
        revise_latest: reviseLatest,
      },
    }),
  );
  await page.route('**/api/bots', (route) =>
    route.fulfill({
      json: {
        ok: true,
        bots: [
          {
            handle: 'main',
            display_name: '',
            avatar: { kind: 'mascot' },
            role: 'Main Bot',
            agent_name: 'codex',
            session_id: 'ses_main',
            builtin: true,
          },
          bot,
        ],
      },
    }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/bootstrap`, (route) =>
    route.fulfill({
      json: {
        session,
        capabilities: { can_chat: true },
        agents: [{ id: 'agt-codex', name: 'codex', backend: 'codex', enabled: true }],
        default_agent_name: 'codex',
        config: { ui: { show_agent_activity: false } },
        messages: state.messages,
        queued: [],
        next_after_id: null,
        next_before_id: null,
        draft: { text: draft, updated_at: null },
        turn_state: turnState,
        unread_count: 0,
        first_unread_message_id: null,
      },
    }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}`, (route) => route.fulfill({ json: session }));
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/queue`, (route) =>
    route.fulfill({ json: { queued: [] } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/turn-state`, (route) =>
    route.fulfill({ json: turnState }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/activity**`, (route) =>
    route.fulfill({ json: { groups: [] } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/draft`, (route) =>
    route.fulfill({ json: { ok: true, draft: { text: draft, updated_at: null } } }),
  );
  await page.route(`**/api/inbox/${BOT_SESSION_ID}/read`, (route) =>
    route.fulfill({ json: { ok: true } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/mark-read`, (route) =>
    route.fulfill({ json: { ok: true } }),
  );
  await page.route(`**/api/sessions/${BOT_SESSION_ID}/messages**`, (route) =>
    route.fulfill({
      json: { messages: state.messages, next_before_id: null, next_after_id: null },
    }),
  );

  const emitMessageUpdated = async (updated: FixtureMessage) => {
    const idx = state.messages.findIndex((m) => m.id === updated.id);
    if (idx >= 0) state.messages[idx] = updated;
    await page.evaluate((payload) => {
      (
        window as unknown as {
          __emitSse: (type: string, data: object) => void;
        }
      ).__emitSse('message.updated', payload);
    }, updated);
  };

  return { denied, emitMessageUpdated };
}

function buildLongConversation(lang: Lang): {
  messages: FixtureMessage[];
  aboveId: string;
  anchorId: string;
  latestId: string;
} {
  const nowMs = Date.now();

  const messages: FixtureMessage[] = [];
  for (let i = 1; i <= 26; i += 1) {
    const id = `m_${String(i).padStart(2, '0')}`;
    const created = new Date(nowMs - (30 - i) * 60_000).toISOString();
    if (i === 6) {
      // Tall multi-paragraph row above the anchor for scenario (iii).
      messages.push(
        makeMessage(
          id,
          'agent',
          tText(
            lang,
            '第一段：试用登录的安全审查报告已经整理完毕，包含依赖升级清单和复验时间安排。\n\n第二段：帮助文档的正文和浅色截图已经放入清单，等发布说明一起收尾。\n\n第三段：数据看板新增了试用转正栏目，周三上线后开始记录数据。\n\n第四段：回滚预案演练过一次，全程用时十一分钟，值班同学已确认。',
            'Paragraph 1: The trial sign-in security review report is organized with the dependency upgrade checklist and re-check schedule.\n\nParagraph 2: The help page text and light screenshots are in the checklist, ready to close with the release notes.\n\nParagraph 3: The dashboard adds a trial conversion column that begins collecting data after Wednesday launch.\n\nParagraph 4: The rollback plan was rehearsed once in eleven minutes and the on-call engineer confirmed.',
          ),
          created,
          { revision: 1, revised_at: null, read_at: created },
        ),
      );
    } else if (i === 8) {
      // Anchor row for scenarios (iii) and (iv).
      messages.push(
        makeMessage(
          id,
          'agent',
          tText(
            lang,
            '锚点消息：这里记录本周上线清单的核心节点，用于验证改写时视口位置保持不动。',
            'Anchor message: this tracks this week’s launch checklist milestones to verify viewport position stability during rewrites.',
          ),
          created,
          { revision: 1, revised_at: null, read_at: created },
        ),
      );
    } else if (i === 26) {
      // Latest message for scenarios (i), (ii), and (v).
      messages.push(
        makeMessage(
          id,
          'agent',
          tText(
            lang,
            '上线改到周三了，清单和日历都已更新。帮助文档还差截图，用浅色还是深色？',
            'The launch is moved to Wednesday; the checklist and calendar are updated. Help pages still need screenshots: light or dark?',
          ),
          created,
          {
            revision: 1,
            revised_at: null,
            read_at: created,
            content: {
              quick_replies: [
                tText(lang, '按建议，用浅色', 'Light, as suggested'),
                tText(lang, '用深色', 'Dark'),
              ],
            },
          },
        ),
      );
    } else if (i % 2 === 1) {
      messages.push(
        makeMessage(
          id,
          'user',
          tText(lang, `第 ${i} 条问题：确认一下清单里的进度和风险项。`, `Question ${i}: confirm checklist progress and risk items.`),
          created,
        ),
      );
    } else {
      messages.push(
        makeMessage(
          id,
          'agent',
          tText(
            lang,
            `第 ${i} 条回复：各项进度按计划推进，重点关注试用登录复验与帮助文档截图。`,
            `Reply ${i}: items are moving on schedule, focusing on the trial sign-in re-check and help screenshots.`,
          ),
          created,
          { revision: 1, revised_at: null, read_at: created },
        ),
      );
    }
  }
  return { messages, aboveId: 'm_06', anchorId: 'm_08', latestId: 'm_26' };
}

for (const viewportCase of [
  { name: 'phone', size: NARROW },
  { name: 'desktop', size: DESKTOP },
] as const) {
  for (const lang of ['zh', 'en'] as const) {
    test.describe(`revise-latest behaviors (${viewportCase.name}, ${lang})`, () => {
      test('(i) pinned at bottom: rewrite replaces words, stays pinned, and watched-land shows no since-line', async ({
        page,
      }) => {
        const { messages, latestId } = buildLongConversation(lang);
        const latest = messages.find((m) => m.id === latestId)!;
        const { denied, emitMessageUpdated } = await serveReviseChat(page, { lang, messages });
        await page.setViewportSize(viewportCase.size);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });

        const transcript = page.getByTestId('chat-transcript');
        const latestRow = transcript.locator(`[data-message-id="${latestId}"]`);
        await expect(latestRow).toBeVisible();

        // Ensure pinned at the bottom before the live rewrite arrives.
        await expect
          .poll(() =>
            transcript.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight),
          )
          .toBeLessThanOrEqual(2);

        const now = new Date();
        const revisedAt = new Date(now.getTime() + 60_000).toISOString();
        const newText = tText(
          lang,
          '上线改到周三了，清单和日历都已更新。\n\n复验约在周二上午十点，首席安全官来做。\n\n帮助文档的截图我先按浅色做了一版，要不要再出一套深色的？',
          'The launch is moved to Wednesday; the checklist and calendar are updated.\n\nThe re-check is booked for Tuesday at ten, with the security lead.\n\nI made the help screenshots in light first. Should I make a dark set too?',
        );
        await emitMessageUpdated({
          ...latest,
          text: newText,
          revision: 2,
          revised_at: revisedAt,
          seen_revision: null,
          content: {
            quick_replies: [
              tText(lang, '再出一套深色', 'Make a dark set'),
              tText(lang, '浅色就够', 'Light is enough'),
            ],
          },
        });

        await expect(latestRow).toContainText(
          tText(lang, '复验约在周二上午十点', 'The re-check is booked for Tuesday at ten'),
        );
        await expect(latestRow.locator('[data-message-rewritten]')).toContainText(
          tText(lang, '改过', 'Rewritten'),
        );
        // Watched land: no since-line shown.
        await expect(latestRow.locator('[data-since-line]')).toHaveCount(0);
        // Viewport stays pinned to the bottom.
        await expect
          .poll(() =>
            transcript.evaluate((el) => el.scrollHeight - el.scrollTop - el.clientHeight),
          )
          .toBeLessThanOrEqual(2);
        expect(denied).toEqual([]);
      });

      test('(i-b) unfocused visible window does not count as watched land: since-line is shown', async ({
        page,
      }) => {
        const { messages, latestId } = buildLongConversation(lang);
        const latest = messages.find((m) => m.id === latestId)!;
        const { denied, emitMessageUpdated } = await serveReviseChat(page, { lang, messages });
        await page.setViewportSize(viewportCase.size);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });

        const transcript = page.getByTestId('chat-transcript');
        const latestRow = transcript.locator(`[data-message-id="${latestId}"]`);
        await expect(latestRow).toBeVisible();

        // Simulate switching to another app while the browser stays visible (hasFocus -> false + window blur).
        await page.evaluate(() => {
          document.hasFocus = () => false;
          window.dispatchEvent(new Event('blur'));
        });

        await emitMessageUpdated({
          ...latest,
          text: tText(
            lang,
            '窗口失焦期间改写的内容：上线时间调整为周三。',
            'Rewritten while window was unfocused: launch moved to Wednesday.',
          ),
          revision: 2,
          revised_at: new Date(Date.now() + 60_000).toISOString(),
          seen_revision: null,
        });

        await expect(latestRow).toContainText(
          tText(lang, '窗口失焦期间改写的内容', 'Rewritten while window was unfocused'),
        );
        await expect(latestRow.locator('[data-since-line]')).toHaveText(
          tText(lang, '你上次看过之后改写过', 'Rewritten since you last looked'),
        );

        // Return focus: a subsequent live rewrite (rev 3) while focused IS watched (no since-line).
        await page.evaluate(() => {
          document.hasFocus = () => true;
          window.dispatchEvent(new Event('focus'));
        });
        await page.waitForTimeout(50);
        await emitMessageUpdated({
          ...latest,
          text: tText(
            lang,
            '回到窗口后当面改写的第三版。',
            'Third revision rewritten while back in focus.',
          ),
          revision: 3,
          revised_at: new Date(Date.now() + 120_000).toISOString(),
          seen_revision: null,
        });
        await expect(latestRow).toContainText(
          tText(lang, '回到窗口后当面改写的第三版', 'Third revision rewritten while back in focus'),
        );
        await expect(latestRow.locator('[data-since-line]')).toHaveCount(0);
        expect(denied).toEqual([]);
      });

      test('(ii) scrolled up far above message: scrollTop unchanged, no divider/line while scrolled up, since-line shows on return', async ({
        page,
      }) => {
        const { messages, latestId } = buildLongConversation(lang);
        const latest = messages.find((m) => m.id === latestId)!;
        const { denied, emitMessageUpdated } = await serveReviseChat(page, { lang, messages });
        await page.setViewportSize(viewportCase.size);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });

        const transcript = page.getByTestId('chat-transcript');
        await expect(transcript.locator(`[data-message-id="${latestId}"]`)).toBeVisible();

        // Scroll far up via real wheel input so Transcript unpins and captures a top anchor.
        const box = (await transcript.boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        for (let step = 0; step < 8; step += 1) {
          await page.mouse.wheel(0, -400);
          await page.waitForTimeout(40);
        }
        await page.waitForTimeout(200);

        const beforeScrollTop = await transcript.evaluate((el) => el.scrollTop);
        expect(beforeScrollTop).toBeLessThan(
          await transcript.evaluate((el) => el.scrollHeight - el.clientHeight - 300),
        );

        const revisedAt = new Date(Date.now() + 60_000).toISOString();
        await emitMessageUpdated({
          ...latest,
          text: tText(
            lang,
            '改写后的最新内容：复验约在周二上午十点，所有材料都已齐备。',
            'Rewritten latest content: the re-check is booked for Tuesday at ten, all materials ready.',
          ),
          revision: 2,
          revised_at: revisedAt,
          seen_revision: null,
        });
        await page.waitForTimeout(150);

        // Nothing moves while scrolled up, and nothing marks the session unread.
        const afterScrollTop = await transcript.evaluate((el) => el.scrollTop);
        expect(Math.abs(afterScrollTop - beforeScrollTop)).toBeLessThanOrEqual(1);
        await expect(page.locator('[data-unread-divider]')).toHaveCount(0);
        await expect(page.locator('[data-unread-jump-chip]')).toHaveCount(0);

        // Scroll back down to the rewritten message: since-line IS shown because it landed out of view.
        await transcript.evaluate((el) => {
          el.scrollTop = el.scrollHeight;
        });
        const latestRow = transcript.locator(`[data-message-id="${latestId}"]`);
        await expect(latestRow).toContainText(
          tText(lang, '改写后的最新内容', 'Rewritten latest content'),
        );
        await expect(latestRow.locator('[data-since-line]')).toHaveText(
          tText(lang, '你上次看过之后改写过', 'Rewritten since you last looked'),
        );
        expect(denied).toEqual([]);
      });

      test('(iii) a row ABOVE the anchor is rewritten and gets shorter: anchor row position does not change', async ({
        page,
      }) => {
        const { messages, aboveId, anchorId, latestId } = buildLongConversation(lang);
        const above = messages.find((m) => m.id === aboveId)!;
        const { denied, emitMessageUpdated } = await serveReviseChat(page, { lang, messages });
        await page.setViewportSize(viewportCase.size);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });

        const transcript = page.getByTestId('chat-transcript');
        const anchorRow = transcript.locator(`[data-message-id="${anchorId}"]`);
        await expect(transcript.locator(`[data-message-id="${latestId}"]`)).toBeVisible();

        // Leave tail via a tiny upward wheel input (no large smooth-scroll momentum),
        // then place `anchorRow` near the top of the viewport with `aboveId` completely above it.
        const box = (await transcript.boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.wheel(0, -20);
        await page.waitForTimeout(150);
        await transcript.evaluate((el, targetId) => {
          const target = el.querySelector<HTMLElement>(`[data-message-id="${targetId}"]`);
          if (!target) return;
          const elRect = el.getBoundingClientRect();
          const tRect = target.getBoundingClientRect();
          el.scrollTop += tRect.top - elRect.top - 16;
        }, anchorId);
        // Wait for the scroll event + anchor capture to settle with `aboveId` strictly above the viewport.
        await page.waitForTimeout(200);

        const geometry = await transcript.evaluate(
          (el, ids) => {
            const view = el.getBoundingClientRect();
            const aboveEl = el.querySelector<HTMLElement>(`[data-message-id="${ids.aboveId}"]`)!;
            const anchorEl = el.querySelector<HTMLElement>(`[data-message-id="${ids.anchorId}"]`)!;
            return {
              bottomGap: el.scrollHeight - el.scrollTop - el.clientHeight,
              aboveBelowTop: aboveEl.getBoundingClientRect().bottom - view.top,
              anchorOffset: anchorEl.getBoundingClientRect().top - view.top,
            };
          },
          { aboveId, anchorId },
        );
        expect(geometry.bottomGap).toBeGreaterThan(100);
        expect(geometry.aboveBelowTop).toBeLessThan(0);
        expect(geometry.anchorOffset).toBeGreaterThanOrEqual(0);

        const beforeAnchorTop = await anchorRow.evaluate((el) => el.getBoundingClientRect().top);
        const beforeAboveHeight = await transcript
          .locator(`[data-message-id="${aboveId}"]`)
          .evaluate((el) => el.getBoundingClientRect().height);

        await emitMessageUpdated({
          ...above,
          text: tText(lang, '精简后的一行结论。', 'Shortened one-line conclusion.'),
          revision: 2,
          revised_at: new Date(Date.now() + 60_000).toISOString(),
          seen_revision: 2,
        });

        await expect(transcript.locator(`[data-message-id="${aboveId}"]`)).toContainText(
          tText(lang, '精简后的一行结论', 'Shortened one-line conclusion'),
        );
        await page.waitForTimeout(100);

        const afterAboveHeight = await transcript
          .locator(`[data-message-id="${aboveId}"]`)
          .evaluate((el) => el.getBoundingClientRect().height);
        expect(afterAboveHeight).toBeLessThan(beforeAboveHeight - 40);

        const afterAnchorTop = await anchorRow.evaluate((el) => el.getBoundingClientRect().top);
        expect(Math.abs(afterAnchorTop - beforeAnchorTop)).toBeLessThanOrEqual(2);
        expect(denied).toEqual([]);
      });

      test('(iv) the anchor row itself is rewritten taller: height grows, top stays steady, and scroll stays unpinned', async ({
        page,
      }) => {
        const { messages, anchorId, latestId } = buildLongConversation(lang);
        const anchor = messages.find((m) => m.id === anchorId)!;
        const { denied, emitMessageUpdated } = await serveReviseChat(page, { lang, messages });
        await page.setViewportSize(viewportCase.size);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });

        const transcript = page.getByTestId('chat-transcript');
        const anchorRow = transcript.locator(`[data-message-id="${anchorId}"]`);
        await expect(transcript.locator(`[data-message-id="${latestId}"]`)).toBeVisible();

        const box = (await transcript.boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.wheel(0, -20);
        await page.waitForTimeout(150);
        await transcript.evaluate((el, targetId) => {
          const target = el.querySelector<HTMLElement>(`[data-message-id="${targetId}"]`);
          if (!target) return;
          const elRect = el.getBoundingClientRect();
          const tRect = target.getBoundingClientRect();
          el.scrollTop += tRect.top - elRect.top - 16;
        }, anchorId);
        await page.waitForTimeout(200);

        const before = await anchorRow.evaluate((el) => {
          const rect = el.getBoundingClientRect();
          return { top: rect.top, height: rect.height };
        });
        const beforeBottomGap = await transcript.evaluate(
          (el) => el.scrollHeight - el.scrollTop - el.clientHeight,
        );
        expect(beforeBottomGap).toBeGreaterThan(100);

        await emitMessageUpdated({
          ...anchor,
          text: tText(
            lang,
            '锚点消息改写后更长了：第一段补充复验时间。\n\n第二段补充帮助文档和官网首页的同步安排。\n\n第三段补充上线当天的值班与回滚确认。\n\n第四段补充客服话术和监控告警的最后核对清单。',
            'Anchor message rewritten longer: paragraph 1 adds re-check timing.\n\nParagraph 2 adds help pages and website home sync.\n\nParagraph 3 adds launch-day on-call and rollback confirmation.\n\nParagraph 4 adds final checks for support replies and monitoring alerts.',
          ),
          revision: 2,
          revised_at: new Date(Date.now() + 60_000).toISOString(),
          seen_revision: 2,
        });

        await expect(anchorRow).toContainText(
          tText(lang, '锚点消息改写后更长了', 'Anchor message rewritten longer'),
        );
        await page.waitForTimeout(100);

        const after = await anchorRow.evaluate((el) => {
          const rect = el.getBoundingClientRect();
          return { top: rect.top, height: rect.height };
        });
        const afterBottomGap = await transcript.evaluate(
          (el) => el.scrollHeight - el.scrollTop - el.clientHeight,
        );
        expect(after.height).toBeGreaterThan(before.height + 60);
        expect(Math.abs(after.top - before.top)).toBeLessThanOrEqual(2);
        expect(afterBottomGap).toBeGreaterThan(100);
        expect(denied).toEqual([]);
      });

      test('(vi) an unheld live rewrite arriving before bootstrap is applied once bootstrap lands', async ({
        page,
      }) => {
        const { messages, latestId } = buildLongConversation(lang);
        const latest = messages.find((m) => m.id === latestId)!;
        // Snapshot the stale rev-1 payload that the in-flight bootstrap will return later.
        const staleBootstrapMessages = messages.map((m) => ({ ...m }));
        const { denied } = await serveReviseChat(page, { lang, messages: staleBootstrapMessages });

        // Hold the bootstrap response so a live revision 2 event arrives BEFORE `messages` contains `latestId`.
        let releaseBootstrap!: () => void;
        const bootstrapArrived = new Promise<void>((resolve) => {
          releaseBootstrap = resolve;
        });
        let bootstrapReached!: () => void;
        const waitBootstrapRequest = new Promise<void>((resolve) => {
          bootstrapReached = resolve;
        });
        await page.route(`**/api/sessions/${BOT_SESSION_ID}/bootstrap`, async (route) => {
          bootstrapReached();
          await bootstrapArrived;
          // Fulfill with the stale rev-1 messages captured before the live rewrite arrived.
          await route.fallback();
        });

        await page.setViewportSize(viewportCase.size);
        const nav = open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });
        await waitBootstrapRequest;

        // Emit revision 2 directly over SSE WITHOUT mutating the held bootstrap's rev-1 messages.
        const rev2Payload = {
          ...latest,
          text: tText(
            lang,
            '未加载前到达的改写版本（rev 2）。',
            'Rewrite that arrived before bootstrap loaded (rev 2).',
          ),
          revision: 2,
          revised_at: new Date(Date.now() + 60_000).toISOString(),
          seen_revision: 2,
        };
        await page.evaluate((payload) => {
          (
            window as unknown as {
              __emitSse: (type: string, data: object) => void;
            }
          ).__emitSse('message.updated', payload);
        }, rev2Payload);

        // Now let the older bootstrap response (still carrying rev 1) finish.
        releaseBootstrap();
        await nav;

        const latestRow = page.getByTestId('chat-transcript').locator(`[data-message-id="${latestId}"]`);
        await expect(latestRow).toContainText(
          tText(lang, '未加载前到达的改写版本（rev 2）', 'Rewrite that arrived before bootstrap loaded (rev 2)'),
        );
        expect(denied).toEqual([]);
      });

      test('(v) a rewrite lands while typing in the composer: composer position and typed text are unchanged', async ({
        page,
      }) => {
        const { messages, latestId } = buildLongConversation(lang);
        const latest = messages.find((m) => m.id === latestId)!;
        const { denied, emitMessageUpdated } = await serveReviseChat(page, { lang, messages });
        await page.setViewportSize(viewportCase.size);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme: 'light' });

        const transcript = page.getByTestId('chat-transcript');
        const latestRow = transcript.locator(`[data-message-id="${latestId}"]`);
        await expect(latestRow).toBeVisible();

        const composerInput = page
          .locator('[data-composer-input="true"], [contenteditable="true"], textarea:not([disabled])')
          .first();
        await composerInput.click();
        const draft = tText(
          lang,
          '浅色就行，不过首页那张图要换一下',
          'Light is fine, but the home page image needs a swap',
        );
        await page.keyboard.type(draft);
        await expect(composerInput).toContainText(draft);

        const beforeComposerBox = (await composerInput.boundingBox())!;

        await emitMessageUpdated({
          ...latest,
          text: tText(
            lang,
            '上线改到周三了。\n\n复验约在周二上午十点，首席安全官来做。\n\n帮助文档截图已放进清单，需要深色版吗？',
            'Launch moved to Wednesday.\n\nRe-check is booked for Tuesday at ten with the security lead.\n\nHelp screenshots are in the checklist; need dark too?',
          ),
          revision: 2,
          revised_at: new Date(Date.now() + 60_000).toISOString(),
          seen_revision: null,
        });

        await expect(latestRow).toContainText(
          tText(lang, '复验约在周二上午十点', 'Re-check is booked for Tuesday at ten'),
        );
        await page.waitForTimeout(100);

        const afterComposerBox = (await composerInput.boundingBox())!;
        expect(Math.abs(afterComposerBox.y - beforeComposerBox.y)).toBeLessThanOrEqual(1);
        expect(Math.abs(afterComposerBox.height - beforeComposerBox.height)).toBeLessThanOrEqual(1);
        await expect(composerInput).toContainText(draft);
        expect(denied).toEqual([]);
      });
    });
  }
}

// Phone screenshots of the built UI for visual comparison against design frames rw-*.jpg.
// Run with REVISED_SHOTS_DIR=<dir> to write the PNGs; assertions always verify the states.
test.describe('phone built-UI visual states (390x844, zh/en, light/dark)', () => {
  const now = new Date();
  const y = now.getFullYear();
  const mo = now.getMonth();
  const d = now.getDate();

  for (const lang of ['zh', 'en'] as const) {
    for (const theme of ['light', 'dark'] as const) {
      test(`heads (plain + rewritten) ${lang} ${theme}`, async ({ page }) => {
        const messages: FixtureMessage[] = [
          makeMessage(
            'm1',
            'user',
            tText(lang, '欢迎流程周一能上线吗？', 'Can the welcome flow ship on Monday?'),
            localIso(y, 9, 31, 16, 0),
          ),
          makeMessage(
            'm2',
            'agent',
            tText(
              lang,
              '能。清单上还剩两项：安全审查和帮助文档，都排在周五。',
              'Yes. Two items are left on the checklist, the security review and the help pages, both set for Friday.',
            ),
            localIso(y, 9, 31, 16, 1),
            { revision: 1, revised_at: null },
          ),
          makeMessage(
            'm3',
            'agent',
            tText(
              lang,
              '安全审查周五下午出了结果：试用登录有一处要改，改完要再验一次。\n\n所以周一上不了。上线改到周三，还是周一先上不含试用登录的那一半？我的建议：改到周三。',
              'The security review came back Friday afternoon: one thing in trial sign-in has to change, and be checked again after.\n\nSo Monday is out. Move the launch to Wednesday, or ship the half without trial sign-in on Monday? My suggestion: Wednesday.',
            ),
            localIso(y, 9, 31, 17, 10),
            {
              revision: 2,
              revised_at: localIso(y, 9, 31, 17, 40),
              seen_revision: 2,
              content: {
                quick_replies: [
                  tText(lang, '改到周三', 'Move it to Wednesday'),
                  tText(lang, '周一先上一半', 'Ship half on Monday'),
                ],
                quick_reply_chosen: tText(lang, '改到周三', 'Move it to Wednesday'),
              },
            },
          ),
          makeMessage(
            'm4',
            'user',
            tText(lang, '改到周三', 'Move it to Wednesday'),
            localIso(y, mo, d, 10, 0),
          ),
          makeMessage(
            'm5',
            'agent',
            tText(
              lang,
              '上线改到周三了，清单和日历都已更新。\n\n帮助文档还差截图。截图用浅色还是深色？我的建议：浅色，和官网一致。',
              'The launch is moved to Wednesday; the checklist and the calendar are updated.\n\nThe help pages still need screenshots. Light or dark? My suggestion: light, to match the website.',
            ),
            localIso(y, mo, d, 15, 20),
            {
              revision: 2,
              revised_at: localIso(y, mo, d, 15, 42),
              seen_revision: 2,
              content: {
                quick_replies: [
                  tText(lang, '按建议，用浅色', 'Light, as suggested'),
                  tText(lang, '用深色', 'Dark'),
                ],
              },
            },
          ),
        ];

        await serveReviseChat(page, { lang, messages });
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await page.setViewportSize(NARROW);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme });

        await expect(page.locator('[data-message-id="m2"] [data-message-rewritten]')).toHaveCount(0);
        await expect(page.locator('[data-message-id="m3"] [data-message-rewritten]')).toHaveText(
          tText(lang, '改过', 'Rewritten'),
        );
        await expect(page.locator('[data-message-id="m5"] [data-message-rewritten]')).toHaveText(
          tText(lang, '改过', 'Rewritten'),
        );
        await expect(
          page.locator('[data-message-id="m5"] button').first(),
        ).toBeEnabled();

        if (SHOTS_DIR) {
          mkdirSync(SHOTS_DIR, { recursive: true });
          await page.waitForTimeout(250);
          await page.screenshot({ path: join(SHOTS_DIR, `phone-heads-${lang}-${theme}.png`) });
        }
      });

      test(`since-line ${lang} ${theme}`, async ({ page }) => {
        const messages: FixtureMessage[] = [
          makeMessage(
            'm1',
            'user',
            tText(lang, '改到周三', 'Move it to Wednesday'),
            localIso(y, mo, d, 10, 0),
          ),
          makeMessage(
            'm2',
            'agent',
            tText(
              lang,
              '上线改到周三了，清单和日历都已更新。\n\n复验约在周二上午十点，首席安全官来做。\n\n帮助文档的截图我先按浅色做了一版，放在清单里。要不要再出一套深色的？你不回，就只用浅色。',
              'The launch is moved to Wednesday; the checklist and the calendar are updated.\n\nThe re-check is booked for Tuesday at ten, with the security lead.\n\nI made the help screenshots in light and put them in the checklist. Should I make a dark set too? If you do not answer, light only.',
            ),
            localIso(y, mo, d, 14, 0),
            {
              revision: 2,
              read_at: localIso(y, mo, d, 14, 15),
              revised_at: localIso(y, mo, d, 15, 42),
              seen_revision: null,
              content: {
                quick_replies: [
                  tText(lang, '再出一套深色', 'Make a dark set'),
                  tText(lang, '浅色就够', 'Light is enough'),
                ],
              },
            },
          ),
        ];

        await serveReviseChat(page, { lang, messages });
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await page.setViewportSize(NARROW);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme });

        await expect(page.locator('[data-message-id="m2"] [data-head-stamp]')).toHaveCount(0);
        await expect(page.locator('[data-message-id="m2"] [data-message-rewritten]')).toHaveClass(/text-mint-ink/);
        await expect(page.locator('[data-message-id="m2"] [data-since-line]')).toHaveText(
          tText(lang, '你上次看过之后改写过', 'Rewritten since you last looked'),
        );

        if (SHOTS_DIR) {
          mkdirSync(SHOTS_DIR, { recursive: true });
          await page.waitForTimeout(250);
          await page.screenshot({ path: join(SHOTS_DIR, `phone-since-${lang}-${theme}.png`) });
        }
      });

      test(`withdrawn ${lang} ${theme}`, async ({ page }) => {
        const messages: FixtureMessage[] = [
          makeMessage(
            'm1',
            'user',
            tText(lang, '欢迎流程周一能上线吗？', 'Can the welcome flow ship on Monday?'),
            localIso(y, mo, d, 14, 0),
          ),
          makeMessage(
            'm2',
            'agent',
            tText(
              lang,
              '能。清单上还剩两项：安全审查和帮助文档，都排在周五。',
              'Yes. Two items are left on the checklist, the security review and the help pages, both set for Friday.',
            ),
            localIso(y, mo, d, 14, 1),
            { revision: 1, revised_at: null },
          ),
          makeMessage('m3', 'agent', '', localIso(y, mo, d, 15, 30), {
            revision: 2,
            revised_at: localIso(y, mo, d, 15, 48),
            withdrawn: true,
          }),
          makeMessage(
            'm4',
            'agent',
            tText(
              lang,
              '复验约好了：周二上午十点，首席安全官来做。',
              'The re-check is booked: Tuesday at ten, with the security lead.',
            ),
            localIso(y, mo, d, 15, 55),
            { revision: 1, revised_at: null },
          ),
        ];

        await serveReviseChat(page, { lang, messages });
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await page.setViewportSize(NARROW);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme });

        await expect(page.locator('[data-message-id="m3"] [data-head-stamp]')).toHaveText(
          tText(lang, '15:48 撤回', 'Withdrawn 15:48'),
        );
        await expect(page.locator('[data-message-id="m3"] [data-message-bubble]')).toHaveCount(0);

        if (SHOTS_DIR) {
          mkdirSync(SHOTS_DIR, { recursive: true });
          await page.waitForTimeout(250);
          await page.screenshot({ path: join(SHOTS_DIR, `phone-withdrawn-${lang}-${theme}.png`) });
        }
      });

      test(`edited and rewritten: both words in the line under the bubble ${lang} ${theme}`, async ({
        page,
      }) => {
        const longName = tText(
          lang,
          '产品经理 · 欢迎流程与商业化发布总负责人',
          'Product lead for welcome flow & commercial launch',
        );
        const messages: FixtureMessage[] = [
          makeMessage(
            'm1',
            'user',
            tText(lang, '欢迎流程周一能上线吗？', 'Can the welcome flow ship on Monday?'),
            localIso(y, 9, 31, 16, 0),
          ),
          makeMessage(
            'm2',
            'agent',
            tText(
              lang,
              '能。清单上还剩两项：安全审查和帮助文档，都排在周五。',
              'Yes. Two items are left on the checklist, the security review and the help pages, both set for Friday.',
            ),
            localIso(y, 9, 31, 16, 1),
            { edited: true },
          ),
          makeMessage(
            'm3',
            'agent',
            tText(
              lang,
              '安全审查周五下午出了结果：试用登录有一处要改，改完要再验一次。\n\n所以周一上不了。上线改到周三，还是周一先上不含试用登录的那一半？我的建议：改到周三。',
              'The security review came back Friday afternoon: one thing in trial sign-in has to change, and be checked again after.\n\nSo Monday is out. Move the launch to Wednesday, or ship the half without trial sign-in on Monday? My suggestion: Wednesday.',
            ),
            localIso(y, 9, 31, 17, 10),
            {
              revision: 2,
              revised_at: localIso(y, 9, 31, 17, 40),
              seen_revision: 2,
              edited: true,
              content: {
                quick_replies: [
                  tText(lang, '改到周三', 'Move it to Wednesday'),
                  tText(lang, '周一先上一半', 'Ship half on Monday'),
                ],
                quick_reply_chosen: tText(lang, '改到周三', 'Move it to Wednesday'),
              },
            },
          ),
        ];

        await serveReviseChat(page, { lang, messages, botDisplayName: longName });
        await page.emulateMedia({ reducedMotion: 'reduce' });
        await page.setViewportSize(NARROW);
        await open(page, `/chat/${BOT_SESSION_ID}`, { lang, theme });

        const line = page.locator('[data-message-id="m3"] [data-message-time]');
        await expect(line.locator('[data-message-rewritten]')).toHaveText(tText(lang, '改过', 'Rewritten'));
        await expect(line.locator('[data-message-edited]')).toHaveText(tText(lang, '已编辑', 'Edited'));
        await expect(page.locator('[data-message-id="m3"] [data-transcript-head] [data-message-edited]')).toHaveCount(0);

        // Nothing clipped or wrapped at 390 px, and the line is no taller than one with the time alone.
        const plain = (await page.locator('[data-message-id="m1"] .font-mono').boundingBox())!.height;
        const layout = await line.evaluate((element) => {
          const [first, second, time] = Array.from(element.children, (child) => child.getBoundingClientRect());
          return {
            // The words themselves: the mark's target reaches past them on purpose.
            clipped: Array.from(element.children).some((child) => {
              const words = document.createRange();
              words.selectNodeContents(child);
              return words.getBoundingClientRect().right > child.getBoundingClientRect().right + 1;
            }),
            inOrder: first.right <= second.left && second.right <= time.left,
            fits: time.right <= window.innerWidth,
            height: element.getBoundingClientRect().height,
          };
        });
        expect(layout).toEqual({ clipped: false, inOrder: true, fits: true, height: plain });

        // Copied across the bubbles: the words, and neither the marks nor what they say to a screen reader.
        const copied = await page.evaluate(() => {
          const selection = getSelection()!;
          selection.selectAllChildren(document.querySelector('[data-testid="chat-transcript"]')!);
          const text = selection.toString();
          selection.removeAllRanges();
          return text;
        });
        expect(copied).toContain(messages[1].text);
        expect(copied).not.toContain(tText(lang, '改过', 'Rewritten'));
        expect(copied).not.toContain(tText(lang, '已编辑', 'Edited'));

        if (SHOTS_DIR) {
          mkdirSync(SHOTS_DIR, { recursive: true });
          await page.waitForTimeout(250);
          await page.screenshot({ path: join(SHOTS_DIR, `phone-edited-${lang}-${theme}.png`) });
        }
      });
    }
  }
});

test.describe('the earlier versions behind the mark (a finger, 390x844)', () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

  type Version = { revision: number; at: string; text: string; content: Record<string, unknown> };
  const STEPS = ['列出这一版改了什么', '提纲', '话题那段', '余额那段', '急停那段', '配图，浅色深色各一张', '英文版', '核对链接和版本号'];
  const progress = (done: number) =>
    `更新说明，我按这个顺序做：\n\n${STEPS.map((step, index) => `- [${index < done ? 'x' : ' '}] ${step}`).join('\n')}`;
  const long = (change: boolean) =>
    `### 话题\n\n${Array.from({ length: 14 }, (_, n) => `第 ${n + 1} 段：一个话题里，你和一个伙伴聊一件事；原来的会话都还在，只是换了个地方。`).join('\n\n')}\n\n` +
    `| 来源 | 显示什么 | 多久更新 | 说明 | 备注和其他 |\n|---|---|---|---|---|\n| 订阅余额 | 剩余额度和重置时间 | 每 ${change ? '15' : '5'} 分钟 | 每次请求之后也会更新 | 只有所有者看得到 |\n\n最后一段没有变。`;
  const versionsOf = (texts: string[], contents: Record<string, unknown>[] = []): Version[] =>
    texts.map((text, n) => ({ revision: n + 1, at: localIso(2026, 11, 20, 15, 44, n), text, content: contents[n] ?? {} }));

  const VERSIONS: Record<string, Version[]> = {
    short: versionsOf(['好，周一发之前我再对一遍。', '好，周一上午发之前我再对一遍。']),
    list: versionsOf(Array.from({ length: 8 }, (_, n) => progress(n + 1))),
    long: versionsOf(['### 话题\n\n很短的第一版。', long(false), long(true)]),
    ask: versionsOf(['发吗？', '现在发吗？'], [{ quick_replies: ['发'] }, { quick_replies: ['发', '再等等'] }]),
  };

  async function serve(page: Page, theme: 'light' | 'dark' = 'light') {
    const { emitMessageUpdated } = await serveReviseChat(page, {
      lang: 'zh',
      messages: Object.entries(VERSIONS).map(([id, versions], n) => {
        const newest = versions[versions.length - 1];
        const created = localIso(2026, 11, 20, 15, 40, n);
        return makeMessage(id, 'agent', newest.text, created, {
          revision: newest.revision, revised_at: newest.at, seen_revision: newest.revision, read_at: newest.at, content: newest.content,
        });
      }),
    });
    await page.route(`**/api/sessions/${BOT_SESSION_ID}/messages/*/versions`, (route) => {
      const id = new URL(route.request().url()).pathname.split('/').at(-2)!;
      return route.fulfill({ json: { message_id: id, total: VERSIONS[id].length, versions: VERSIONS[id] } });
    });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await open(page, `/chat/${BOT_SESSION_ID}`, { lang: 'zh', theme });
    return emitMessageUpdated;
  }
  const mark = (page: Page, id: string) => page.locator(`[data-message-id="${id}"] [data-message-rewritten]`);
  const sheet = (page: Page) => page.getByRole('dialog');
  async function openVersions(page: Page, id: string) {
    await mark(page, id).scrollIntoViewIfNeeded();
    await mark(page, id).tap();
    await expect(sheet(page).getByRole('slider')).toBeVisible();
  }
  /** One finger, through the browser's own touch handling: it decides what scrolls and what is a gesture. */
  async function drag(page: Page, from: [number, number], to: [number, number]) {
    const cdp = await page.context().newCDPSession(page);
    const send = (type: 'touchStart' | 'touchMove' | 'touchEnd', points: [number, number][]) =>
      cdp.send('Input.dispatchTouchEvent', { type, touchPoints: points.map(([x, y]) => ({ x, y })) });
    await send('touchStart', [from]);
    for (let step = 1; step <= 10; step += 1) {
      await send('touchMove', [[from[0] + ((to[0] - from[0]) * step) / 10, from[1] + ((to[1] - from[1]) * step) / 10]]);
    }
    await send('touchEnd', []);
    await cdp.detach();
  }
  async function shot(page: Page, name: string) {
    if (!SHOTS_DIR) return;
    mkdirSync(SHOTS_DIR, { recursive: true });
    await page.waitForTimeout(300);
    await page.screenshot({ path: join(SHOTS_DIR, `versions-${name}.png`) });
  }

  test('the mark is a 40 px target that takes nothing from the buttons above it or the row below', async ({ page }) => {
    await serve(page);
    const reach = async (id: string) => {
      await expect(async () => {
        await mark(page, id).evaluate((element) => element.scrollIntoView({ block: 'center' }));
        await page.waitForTimeout(100);
        await expect(mark(page, id)).toBeInViewport({ timeout: 1 });
      }).toPass();
      return mark(page, id).evaluate((element) => {
        const box = element.getBoundingClientRect();
        const x = box.left + box.width / 2;
        const hit = (y: number) => element.contains(document.elementFromPoint(x, y));
        let [top, bottom] = [box.top, box.bottom];
        while (hit(top - 1)) top -= 1;
        while (hit(bottom + 1)) bottom += 1;
        const buttons = Array.from(element.closest('[data-message-id]')!.querySelectorAll('button')).filter((each) => each !== element);
        const covered = buttons.filter((each) => {
          const own = each.getBoundingClientRect();
          return [own.top + 1, own.bottom - 1].some((y) => !each.contains(document.elementFromPoint(own.left + 12, y)));
        });
        const next = element.closest('[data-message-id]')!.nextElementSibling?.getBoundingClientRect().top ?? Infinity;
        return { below: bottom - next, height: Math.round(bottom - top), line: box.height, buttons: buttons.length, covered: covered.length };
      });
    };
    const plain = await reach('short');
    expect(plain.height).toBeGreaterThanOrEqual(39);
    expect(plain.below).toBeLessThanOrEqual(0.5);
    expect(plain.line).toBeLessThanOrEqual(15);
    const asking = await reach('ask');
    expect(asking.height).toBeGreaterThanOrEqual(27);
    expect(asking.buttons).toBeGreaterThanOrEqual(2);
    expect(asking.covered).toBe(0);
  });

  for (const theme of ['light', 'dark'] as const) {
    test(`a tap opens the newest version, a swipe and the track go through the others ${theme}`, async ({ page }) => {
      const emit = await serve(page, theme);
      await openVersions(page, 'short');
      await expect(sheet(page)).toContainText('第 2 版，共 2 版2026-12-20 15:44:01');
      await expect(sheet(page).locator('[data-version-page] ins')).toHaveText('上午');
      await shot(page, `short-${theme}`);
      await page.keyboard.press('Escape');

      await openVersions(page, 'list');
      await expect(sheet(page).locator('[data-version-page] input[data-changed-piece]')).toHaveCount(1);
      await shot(page, `list-${theme}`);
      const next = sheet(page).getByRole('button', { name: '下一版' });
      const place = (await next.boundingBox())!;
      const body = (await sheet(page).locator('[data-version-body]').boundingBox())!;
      const middle = body.y + body.height / 2;
      await drag(page, [100, middle], [260, middle + 8]);
      await expect(sheet(page)).toContainText('第 7 版，共 8 版');
      await drag(page, [260, middle], [100, middle + 8]);
      await expect(sheet(page)).toContainText('第 8 版，共 8 版');
      const track = (await sheet(page).getByRole('slider').boundingBox())!;
      await page.touchscreen.tap(track.x + 4, track.y + 22);
      await expect(sheet(page)).toContainText('第 1 版，共 8 版');
      expect(await next.boundingBox()).toEqual(place);

      // Rewritten once more while he reads: nothing moves but the count.
      const added = { revision: 9, at: localIso(2026, 11, 20, 15, 50, 0), text: `${progress(8)}\n\n都做完了。`, content: {} };
      VERSIONS.list.push(added);
      try {
        await emit(makeMessage('list', 'agent', added.text, localIso(2026, 11, 20, 15, 40, 1), { revision: 9, revised_at: added.at, seen_revision: 8, read_at: added.at }));
        await expect(sheet(page)).toContainText('第 1 版，共 9 版');
      } finally {
        VERSIONS.list.pop();
      }
      await expect(sheet(page).locator('[data-version-segment="new"]')).toHaveCount(1);
      expect(await next.boundingBox()).toEqual(place);
      await shot(page, `news-${theme}`);
    });
  }

  test('a long one opens where the change is, its table scrolls by itself, and a pull at the top closes it', async ({ page }) => {
    await serve(page);
    await openVersions(page, 'long');
    const change = sheet(page).locator('[data-version-page] ins');
    await expect(change).toHaveText('1');
    await expect(change).toBeInViewport();
    await shot(page, 'long');
    // The wide table takes the sideways finger for itself.
    const table = sheet(page).locator('[data-version-page] .vr-table-scroll');
    const row = (await table.boundingBox())!;
    await drag(page, [300, row.y + row.height / 2], [90, row.y + row.height / 2]);
    await expect.poll(() => table.evaluate((element) => element.scrollLeft)).toBeGreaterThan(50);
    await expect(sheet(page)).toContainText('第 3 版，共 3 版');
    // It never gets shorter, and a short version starts at its top.
    const height = (await sheet(page).boundingBox())!.height;
    await sheet(page).getByRole('button', { name: '上一版' }).tap();
    await sheet(page).getByRole('button', { name: '上一版' }).tap();
    await expect(sheet(page).locator('[data-version-page]')).toContainText('很短的第一版。');
    expect((await sheet(page).boundingBox())!.height).toBe(height);
    const body = (await sheet(page).locator('[data-version-body]').boundingBox())!;
    await drag(page, [200, body.y + 40], [206, body.y + 420]);
    await expect(sheet(page)).toHaveCount(0);
    await expect(mark(page, 'long')).toBeVisible();
  });

  test('on a desktop it is a dialog, and what a version offered cannot be pressed', async ({ page }) => {
    await page.setViewportSize(DESKTOP);
    await serve(page);
    await mark(page, 'ask').click();
    const buttons = sheet(page).locator('[data-version-buttons]');
    await expect(buttons).toHaveText('发再等等');
    await expect(buttons.getByRole('button')).toHaveCount(0);
    await shot(page, 'desktop');
    await page.keyboard.press('ArrowLeft');
    await expect(sheet(page)).toContainText('第 1 版，共 2 版');
    await page.keyboard.press('Escape');
    await expect(sheet(page)).toHaveCount(0);
    await expect(mark(page, 'ask')).toBeFocused();
  });
});
