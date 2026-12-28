/**
 * rc37 Row 5 — Point L: DARK AND LIGHT ON TEN PAGES (#6843, WebKit, phone 390x844 & desk 1280x800).
 *
 * 10 pages:
 *   1. Inbox with rows and 待办 (/inbox)
 *   2. Chat with a card that asks (EndTopicCard), code and a table (/chat/<top_rich>)
 *   3. The topic list (/projects phone + sidebar desktop, swipe both sides open, ⋯ menu, long-press sheet, running dot ring)
 *   4. A Project page (/projects/<project_id>)
 *   5. 通讯录 (/contacts)
 *   6. 智能 (/agents)
 *   7. 定时和等待 (/harness)
 *   8. 技能 (/skills)
 *   9. 保险库 (/vaults, made-up entries only)
 *  10. Settings with 模型网关 (/settings/models)
 *
 * Measured (not by eye) in Dark:
 *   - Page background: rgb(8, 8, 18)
 *   - Card (--surface): rgb(16, 23, 30)
 *   - Card on a card (--surface-2 / --card): rgb(20, 28, 37)
 *   - Open menu (--popover): rgb(25, 36, 46)
 *   - Strict lightness ladder: lum(page) < lum(card) < lum(cardOnCard) < lum(popover)
 *   - Frame (tab bar, chat header, Settings header, sidebar): rgb(14, 14, 24)
 *   - Muted text contrast >= 4.5:1 on cards & in open menus across all 10 pages
 *   - Topic rows open to both sides in Dark: both swipe buttons stand out from row; running dot has its ring
 *
 * In Light (`RC37_L_MODE=rc36_light_compare` runs the exact same Light measurements on rc36 ff34b87f42
 * and verifies all 4 Light values match rc37 identically!).
 */

import { readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';
import { expect, test, type Page } from '@playwright/test';
import {
  assertZeroLoopbackViolations,
  installBrowserLoopbackGuard,
  type EgressViolation,
} from './harnessClient';
import {
  attachIssueTracker,
  DESKTOP,
  gotoWithRetry,
  PHONE,
  saveShot,
  setUiLanguage,
  signInPage,
  writePointReport,
  type PageIssueLog,
} from './rc34Row7Client';
import { Rc36Row9ManagedHarness, saveDiagnosticBundle, waitAllVisibleImagesLoaded } from './rc36Row9Client';

type LSeed = {
  main_chat_id: string;
  project_id: string;
  project_name: string;
  top_rich_id: string;
  top_rich_msg_id: string;
  top_run_id: string;
  chat_proj_id: string;
};

const SEND_SEL =
  '[data-composer-root] button[type="submit"], [data-composer-root] button[aria-label*="Send" i], [data-composer-root] button[aria-label*="发送"]';

function parseRgb(str: string | null): [number, number, number] | null {
  if (!str) return null;
  const m = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/.exec(str);
  if (m) return [Number(m[1]), Number(m[2]), Number(m[3])];
  const ok = /oklab\(\s*([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)/.exec(str);
  if (ok) {
    const L = Number(ok[1]);
    const a = Number(ok[2]);
    const b = Number(ok[3]);
    const l_ = L + 0.3963377774 * a + 0.2158037573 * b;
    const m_ = L - 0.1055613458 * a - 0.0638541728 * b;
    const s_ = L - 0.0894841775 * a - 1.2914855480 * b;
    const l3 = l_ * l_ * l_;
    const m3 = m_ * m_ * m_;
    const s3 = s_ * s_ * s_;
    const lin = [
      +4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3,
      -1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3,
      -0.0041960863 * l3 - 0.7034186147 * m3 + 1.7076147010 * s3,
    ];
    const to8 = (c: number) => {
      const clamped = Math.max(0, Math.min(1, c));
      const srgb = clamped <= 0.0031308 ? 12.92 * clamped : 1.055 * Math.pow(clamped, 1 / 2.4) - 0.055;
      return Math.round(srgb * 255);
    };
    return [to8(lin[0]), to8(lin[1]), to8(lin[2])];
  }
  return null;
}

function relLum([r, g, b]: [number, number, number]): number {
  const c = [r, g, b].map((v) => {
    const s = v / 255;
    return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
}

function contrastRatio(a: [number, number, number], b: [number, number, number]): number {
  const la = relLum(a);
  const lb = relLum(b);
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
}

function rgbStr(rgb: [number, number, number] | null): string {
  return rgb ? `rgb(${rgb[0]}, ${rgb[1]}, ${rgb[2]})` : 'null';
}

async function pullTopicRowTouch(page: Page, selector: string, deltaX: number): Promise<void> {
  const loc = page.locator(selector).first();
  await loc.waitFor({ state: 'visible', timeout: 10_000 });
  const box = await loc.boundingBox();
  if (!box) throw new Error(`No boundingBox for ${selector}`);
  const startX = deltaX < 0 ? box.x + box.width - 28 : box.x + 28;
  const y = box.y + box.height / 2;
  await page.evaluate(
    async ({ sel, x0, y0, dx }) => {
      const target = document.querySelector(sel);
      if (!target) return;
      const steps = 10;
      const mk = (type: string, x: number) => {
        const init: PointerEventInit = {
          bubbles: true,
          cancelable: true,
          pointerId: 1,
          pointerType: 'touch',
          isPrimary: true,
          clientX: x,
          clientY: y0,
          buttons: type === 'pointerup' ? 0 : 1,
        };
        target.dispatchEvent(new PointerEvent(type, init));
      };
      mk('pointerdown', x0);
      for (let i = 1; i <= steps; i += 1) {
        await new Promise((r) => setTimeout(r, 14));
        mk('pointermove', x0 + (dx * i) / steps);
      }
      await new Promise((r) => setTimeout(r, 14));
      mk('pointerup', x0 + dx);
    },
    { sel: selector, x0: startX, y0: y, dx: deltaX },
  );
  await page.waitForTimeout(350);
}

async function auditMutedContrast(page: Page, pageLabel: string): Promise<{ checked: number; minRatio: number; failures: Array<Record<string, unknown>> }> {
  return page.evaluate((lbl) => {
    const parse = (s: string): [number, number, number, number] | null => {
      const m = /rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([\d.]+))?\s*\)/.exec(s);
      if (m) return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] !== undefined ? Number(m[4]) : 1];
      const ok = /oklab\(\s*([\d.eE+-]+)\s+([\d.eE+-]+)\s+([\d.eE+-]+)(?:\s*\/\s*([\d.eE+-]+))?\s*\)/.exec(s);
      if (!ok) return null;
      const L = Number(ok[1]), a = Number(ok[2]), b = Number(ok[3]), alpha = ok[4] !== undefined ? Number(ok[4]) : 1;
      const l_ = L + 0.3963377774 * a + 0.2158037573 * b;
      const m_ = L - 0.1055613458 * a - 0.0638541728 * b;
      const s_ = L - 0.0894841775 * a - 1.2914855480 * b;
      const l3 = l_ * l_ * l_, m3 = m_ * m_ * m_, s3 = s_ * s_ * s_;
      const to8 = (c: number) => {
        const cl = Math.max(0, Math.min(1, c));
        return Math.round((cl <= 0.0031308 ? 12.92 * cl : 1.055 * Math.pow(cl, 1 / 2.4) - 0.055) * 255);
      };
      return [
        to8(+4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3),
        to8(-1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3),
        to8(-0.0041960863 * l3 - 0.7034186147 * m3 + 1.7076147010 * s3),
        alpha,
      ];
    };
    const lum = (r: number, g: number, b: number) => {
      const ch = [r, g, b].map((v) => {
        const x = v / 255;
        return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
      });
      return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2];
    };
    const composite = (fg: [number, number, number, number], bg: [number, number, number]): [number, number, number] => {
      const a = fg[3];
      return [
        Math.round(fg[0] * a + bg[0] * (1 - a)),
        Math.round(fg[1] * a + bg[1] * (1 - a)),
        Math.round(fg[2] * a + bg[2] * (1 - a)),
      ];
    };
    const resolveBg = (el: Element): [number, number, number] => {
      const stack: Array<[number, number, number, number]> = [];
      let cur: Element | null = el;
      while (cur) {
        const bg = parse(getComputedStyle(cur).backgroundColor);
        if (bg && bg[3] > 0) stack.push(bg);
        cur = cur.parentElement;
      }
      let out: [number, number, number] = [8, 8, 18];
      for (let i = stack.length - 1; i >= 0; i -= 1) {
        out = composite(stack[i], out);
      }
      return out;
    };

    const failures: Array<Record<string, unknown>> = [];
    let checked = 0;
    let minRatio = 99;
    const nodes = Array.from(document.querySelectorAll('.text-muted, time, [data-todo-answered-word], [role="menuitem"], [data-topic-action]'));
    for (const el of nodes) {
      const rect = el.getBoundingClientRect();
      if (rect.width < 2 || rect.height < 2) continue;
      const text = (el.textContent ?? '').trim();
      if (!text) continue;
      const cs = getComputedStyle(el);
      if (cs.visibility === 'hidden' || Number(cs.opacity) < 0.2) continue;
      // Ignore disabled controls (WCAG 1.4.3 exempts disabled controls)
      if ((el as HTMLButtonElement).disabled || el.getAttribute('aria-disabled') === 'true' || el.closest('[aria-disabled="true"], :disabled')) continue;
      const fg = parse(cs.color);
      if (!fg) continue;
      const bg = resolveBg(el);
      const effFg = composite(fg, bg);
      const la = lum(effFg[0], effFg[1], effFg[2]);
      const lb = lum(bg[0], bg[1], bg[2]);
      const ratio = (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05);
      checked += 1;
      if (ratio < minRatio) minRatio = ratio;
      if (ratio < 4.5) {
        failures.push({
          page: lbl,
          text: text.slice(0, 40),
          fg: `rgb(${effFg.join(',')})`,
          bg: `rgb(${bg.join(',')})`,
          ratio: Number(ratio.toFixed(2)),
        });
      }
    }
    return { checked, minRatio: Number(minRatio.toFixed(2)), failures: failures.slice(0, 10) };
  }, pageLabel);
}

async function measureThemeTokens(page: Page): Promise<{
  pageBg: string;
  cardBg: string;
  cardOnCardBg: string;
  popoverBg: string;
  chromeBg: string;
  sidebarBg: string;
}> {
  return page.evaluate(() => {
    // Measure resolved computed RGB via temporary hidden swatch probes inheriting real CSS variables!
    const measureVar = (varName: string) => {
      const d = document.createElement('div');
      d.style.position = 'fixed';
      d.style.visibility = 'hidden';
      d.style.backgroundColor = `var(${varName})`;
      document.body.appendChild(d);
      const val = getComputedStyle(d).backgroundColor;
      d.remove();
      return val;
    };
    return {
      pageBg: getComputedStyle(document.body).backgroundColor,
      cardBg: measureVar('--surface'),
      cardOnCardBg: measureVar('--surface-2'),
      popoverBg: measureVar('--popover'),
      chromeBg: measureVar('--chrome-background'),
      sidebarBg: measureVar('--sidebar-background'),
    };
  });
}

async function installSyntheticStubs(page: Page, runningTopicId?: string): Promise<void> {
  if (runningTopicId) {
    await page.route('**/api/topic-list**', async (route) => {
      if (route.request().method() !== 'GET' || route.request().url().includes('/row/')) return route.continue();
      const resp = await route.fetch();
      if (!resp.ok()) return route.fulfill({ response: resp });
      const data = await resp.json();
      if (data?.root?.rows && Array.isArray(data.root.rows)) {
        for (const r of data.root.rows) {
          if (r && r.id === runningTopicId) r.agent_status = 'running';
        }
      }
      return route.fulfill({ response: resp, json: data });
    });
  }
  await page.route('**/api/models/quota**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ok: true,
        quota: {
          refresh_interval_seconds: 300,
          sources: [
            {
              source_id: 'q_g0',
              vendor: 'gemini',
              display_name: 'Gemini',
              account_label: 'demo@example.test',
              plan: 'Pro',
              fetched_at: new Date().toISOString(),
              state: 'ok',
              windows: [{ id: 'w', kind: 'weekly', label: 'Weekly', used_pct: 35, resets_at: new Date(Date.now() + 3_600_000).toISOString() }],
            },
          ],
        },
      }),
    }),
  );
  // Made-up Vault entries ONLY (no real keys!) so /vaults renders real cards & muted text in Dark/Light
  await page.route('**/api/vault/secrets**', (route) => {
    if (route.request().method() !== 'GET') return route.continue();
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ok: true,
        secrets: [
          {
            name: 'DEMO_SYNTHETIC_KEY',
            tags: ['demo'],
            kind: 'secret',
            protection: 'standard',
            signer_kind: null,
            source: 'manual',
            description: 'Synthetic demo secret for theme check',
            policy: {},
            last_used_at: null,
            use_count: 0,
            created_at: new Date().toISOString(),
          },
          {
            name: 'DEMO_PROTECTED_TOKEN',
            tags: ['demo'],
            kind: 'secret',
            protection: 'protected',
            signer_kind: null,
            source: 'manual',
            description: 'Synthetic protected entry for card audit',
            policy: {},
            last_used_at: null,
            use_count: 0,
            created_at: new Date().toISOString(),
          },
        ],
        capabilities: { totp_standard: false, totp_protected: false },
      }),
    });
  });
}

test('Row 5 Point L (#6843): Dark & Light on 10 pages, measured RGB ladder, frames, contrast, swipes, running dot, rc36 Light parity', async ({
  browser,
}, testInfo) => {
  test.setTimeout(240_000);
  const mode = (process.env.RC37_L_MODE || 'rc37_full') as 'rc37_full' | 'rc36_light_compare';
  const compareFile = process.env.RC37_L_LIGHT_FILE || '/tmp/rc37-l-light-values.json';
  const engine = testInfo.project.name;
  const label = mode === 'rc36_light_compare' ? 'r5-l-rc36-light-compare' : 'r5-l-dark-light';
  const outDir = path.resolve(process.cwd(), 'e2e/.artifacts/rc37-row5-reports', engine, label);
  const harness = new Rc36Row9ManagedHarness<LSeed>();
  const info = await harness.start('r5_l_theme');
  const origin = info.instances.a.origin;
  const seed = info.seed_meta;

  const violations: EgressViolation[] = [];
  const issues: PageIssueLog = { consoleErrors: [], proxyDrops: [], pageErrors: [], httpErrors: [], retries: 0 };
  const faults: string[] = [];
  const shots: string[] = [];
  const observations: Record<string, unknown> = { mode };
  let egress: unknown = null;

  try {
    // -------------------------------------------------------------------------
    // 1. Seed 1 partner to-do + 1 open EndTopicCard on top_rich_id (only needed for rc37_full)
    // -------------------------------------------------------------------------
    if (mode === 'rc37_full') {
      const ctxSeed = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: 'dark' });
      violations.push(...(await installBrowserLoopbackGuard(ctxSeed)));
      const pSeed = await ctxSeed.newPage();
      await pSeed.addInitScript(() => window.localStorage.setItem('vibe-remote-theme', 'dark'));
      attachIssueTracker(pSeed, issues);
      await signInPage(pSeed, origin);
      await setUiLanguage(pSeed, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
      await gotoWithRetry(pSeed, `${origin}/chat/${seed.top_rich_id}`, 25_000, issues);
      await harness.controlPost('/__control/standin-script', {
        steps: [
          {
            cmd: `printf 'Dark theme urgent todo item' | vibe send main --todo 'DARK_THEME_TODO' --urgent && printf 'Are we ready to wrap up this theme audit topic?' | vibe topic end ${seed.top_rich_id}`,
            hold_after: false,
          },
        ],
      });
      await pSeed.locator('[contenteditable="true"]').first().click();
      await pSeed.keyboard.type('Seed card and todo for L', { delay: 8 });
      await pSeed.locator(SEND_SEL).last().click();
      await expect(pSeed.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 30_000 });
      await pSeed.close().catch(() => {});
      await ctxSeed.close().catch(() => {});
    }

    const tenPages: Array<{ key: string; route: string; readyRe: RegExp }> = [
      { key: '01-inbox', route: '/inbox', readyRe: /Dark theme urgent todo item|Project Theme Audit Chat/i },
      { key: '02-chat-rich', route: `/chat/${seed.top_rich_id}`, readyRe: /dark_ladder/i },
      { key: '03-topics', route: '/projects', readyRe: /Smoke Workspace|Theme Audit Rich Chat/i },
      { key: '04-project', route: `/topics/${seed.project_id}`, readyRe: /Project Theme Audit Chat/i },
      { key: '05-contacts', route: '/contacts', readyRe: /定时和等待|歪比/i },
      { key: '06-intelligence', route: '/agents', readyRe: /Gemini/i },
      { key: '07-waits', route: '/harness', readyRe: /Daily Theme Check 1/i },
      { key: '08-skills', route: '/skills', readyRe: /askill|尚未安装|还没有技能|No skills/i },
      { key: '09-vaults', route: '/vaults', readyRe: /DEMO_PROTECTED_TOKEN/i },
      { key: '10-settings-models', route: '/settings/models', readyRe: /工具|模型网关|添加|Tools|Sources/i },
    ];

    // -------------------------------------------------------------------------
    // 2. DARK audit (Desktop 1280x800 + Phone 390x844) on rc37_full
    // -------------------------------------------------------------------------
    if (mode === 'rc37_full') {
      // 2a. Desktop Dark
      const ctxDarkDesk = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: 'dark' });
      violations.push(...(await installBrowserLoopbackGuard(ctxDarkDesk)));
      const dPage = await ctxDarkDesk.newPage();
      await dPage.addInitScript(() => window.localStorage.setItem('vibe-remote-theme', 'dark'));
      await installSyntheticStubs(dPage, seed.top_run_id);
      attachIssueTracker(dPage, issues);
      await signInPage(dPage, origin);

      const darkContrast: Record<string, unknown> = {};
      for (const item of tenPages) {
        await gotoWithRetry(dPage, `${origin}${item.route}`, 25_000, issues);
        await expect(dPage.locator('body')).toContainText(item.readyRe, { timeout: 15_000 });
        if (item.key === '02-chat-rich') {
          await expect(dPage.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 10_000 });
        }
        await dPage.waitForTimeout(350);
        await waitAllVisibleImagesLoaded(dPage);
        shots.push(await saveShot(dPage, outDir, `dark-desk-${item.key}.png`));
        const c = await auditMutedContrast(dPage, `dark-desk-${item.key}`);
        darkContrast[`desk-${item.key}`] = { checked: c.checked, minRatio: c.minRatio, failCount: c.failures.length };
        if (c.failures.length > 0) {
          faults.push(`R5 L [dark-desk-${item.key} contrast < 4.5]: ${JSON.stringify(c.failures.slice(0, 3))}`);
        }
        if (item.key === '01-inbox') {
          await dPage.locator('[data-inbox-filter="todo"]').first().click();
          await dPage.waitForTimeout(350);
          shots.push(await saveShot(dPage, outDir, 'dark-desk-01b-inbox-todos.png'));
        }
        if (item.key === '02-chat-rich') {
          // Verify chat header frame ([data-chat-header]) base RGB = (14, 14, 24)
          const chatHdrBg = await dPage.locator('[data-chat-header]').first().evaluate((el) => getComputedStyle(el).backgroundColor);
          observations['dark-chat-header-bg'] = chatHdrBg;
          const hdrRgb = parseRgb(chatHdrBg);
          if (!hdrRgb || rgbStr(hdrRgb) !== 'rgb(14, 14, 24)') {
            faults.push(`R5 L [dark chat header]: expected base rgb(14, 14, 24), got ${chatHdrBg}`);
          }
        }
        if (item.key === '10-settings-models') {
          // Verify Settings header frame = rgb(14, 14, 24)
          const settingsHdrBg = await dPage.locator('header').first().evaluate((el) => getComputedStyle(el).backgroundColor);
          observations['dark-settings-header-bg'] = settingsHdrBg;
          const shRgb = parseRgb(settingsHdrBg);
          if (!shRgb || rgbStr(shRgb) !== 'rgb(14, 14, 24)') {
            faults.push(`R5 L [dark settings header]: expected base rgb(14, 14, 24), got ${settingsHdrBg}`);
          }
        }
      }

      // Measure core Dark tokens + real rendered elements (sidebar, card, open ⋯ popover menu!)
      await gotoWithRetry(dPage, `${origin}/inbox`, 25_000, issues);
      await dPage.waitForTimeout(400);
      const darkTokens = await measureThemeTokens(dPage);
      observations['dark-tokens'] = darkTokens;

      // Real sidebar element background
      const sidebarBgActual = await dPage.locator('aside').first().evaluate((el) => getComputedStyle(el).backgroundColor);
      observations['dark-sidebar-actual-bg'] = sidebarBgActual;
      if (rgbStr(parseRgb(sidebarBgActual)) !== 'rgb(14, 14, 24)') {
        faults.push(`R5 L [dark sidebar]: expected rgb(14, 14, 24), got ${sidebarBgActual}`);
      }
      // #6862: sidebar running dot MUST also have its ring cut-out in --sidebar-background rgb(14, 14, 24)!
      const sideRunDot = dPage.locator(`aside [data-flip-id="${seed.top_run_id}"] [data-topic-running]`).first();
      await expect(sideRunDot).toBeVisible({ timeout: 10_000 });
      const sideRunDotBg = await sideRunDot.evaluate((el) => getComputedStyle(el).backgroundColor);
      observations['dark-sidebar-running-dot-ring-bg'] = sideRunDotBg;
      if (rgbStr(parseRgb(sideRunDotBg)) !== 'rgb(14, 14, 24)') {
        faults.push(`R5 L [#6862 dark sidebar running dot ring]: expected rgb(14, 14, 24), got ${sideRunDotBg}`);
      }

      // Open real ⋯ popover menu on sidebar topic row & measure its actual background!
      const sideRow = dPage.locator(`aside [data-flip-id="${seed.top_rich_id}"]`).first();
      await sideRow.hover();
      await sideRow.locator('[data-topic-ellipsis-slot] button, button[aria-haspopup]').first().click();
      await expect(dPage.locator('[data-topic-action]').first()).toBeVisible({ timeout: 8_000 });
      await dPage.waitForTimeout(300);
      const popoverBgActual = await dPage.locator('[data-topic-action]').first().evaluate((el) => {
        let cur: Element | null = el;
        while (cur) {
          const bg = getComputedStyle(cur).backgroundColor;
          if (bg && bg !== 'rgba(0, 0, 0, 0)' && bg !== 'transparent') return bg;
          cur = cur.parentElement;
        }
        return 'none';
      });
      observations['dark-open-menu-actual-bg'] = popoverBgActual;
      const menuContrast = await auditMutedContrast(dPage, 'dark-desk-open-menu');
      if (menuContrast.failures.length > 0) {
        faults.push(`R5 L [dark open menu contrast < 4.5]: ${JSON.stringify(menuContrast.failures.slice(0, 3))}`);
      }
      shots.push(await saveShot(dPage, outDir, 'dark-desk-topic-menu-open.png'));
      await dPage.keyboard.press('Escape');

      // Assert exact Dark RGB ladder: (8,8,18) < (16,23,30) < (20,28,37) < (25,36,46), frame (14,14,24)
      const pRgb = parseRgb(darkTokens.pageBg);
      const cRgb = parseRgb(darkTokens.cardBg);
      const c2Rgb = parseRgb(darkTokens.cardOnCardBg);
      const popRgb = parseRgb(darkTokens.popoverBg);
      const chrRgb = parseRgb(darkTokens.chromeBg);
      if (rgbStr(pRgb) !== 'rgb(8, 8, 18)') faults.push(`R5 L [dark page]: expected rgb(8, 8, 18), got ${darkTokens.pageBg}`);
      if (rgbStr(cRgb) !== 'rgb(16, 23, 30)') faults.push(`R5 L [dark card]: expected rgb(16, 23, 30), got ${darkTokens.cardBg}`);
      if (rgbStr(c2Rgb) !== 'rgb(20, 28, 37)') faults.push(`R5 L [dark card-on-card]: expected rgb(20, 28, 37), got ${darkTokens.cardOnCardBg}`);
      if (rgbStr(popRgb) !== 'rgb(25, 36, 46)') faults.push(`R5 L [dark popover]: expected rgb(25, 36, 46), got ${darkTokens.popoverBg}`);
      if (rgbStr(parseRgb(popoverBgActual)) !== 'rgb(25, 36, 46)') faults.push(`R5 L [dark open menu actual]: expected rgb(25, 36, 46), got ${popoverBgActual}`);
      if (rgbStr(chrRgb) !== 'rgb(14, 14, 24)') faults.push(`R5 L [dark chrome]: expected rgb(14, 14, 24), got ${darkTokens.chromeBg}`);
      if (pRgb && cRgb && c2Rgb && popRgb) {
        const lums = [relLum(pRgb), relLum(cRgb), relLum(c2Rgb), relLum(popRgb)];
        observations['dark-ladder-luminance'] = lums.map((x) => Number(x.toFixed(5)));
        if (!(lums[0] < lums[1] && lums[1] < lums[2] && lums[2] < lums[3])) {
          faults.push(`R5 L [dark ladder]: not strictly ascending lightness: ${JSON.stringify(lums)}`);
        }
      }

      await dPage.close().catch(() => {});
      await ctxDarkDesk.close().catch(() => {});

      // 2b. Phone Dark (390x844, hasTouch: true): 10 pages + tab bar frame + swipe BOTH sides + long-press sheet + running dot ring!
      const ctxDarkPhone = await browser.newContext({ ignoreHTTPSErrors: true, viewport: PHONE, hasTouch: true, colorScheme: 'dark' });
      violations.push(...(await installBrowserLoopbackGuard(ctxDarkPhone)));
      const pPage = await ctxDarkPhone.newPage();
      await pPage.addInitScript(() => window.localStorage.setItem('vibe-remote-theme', 'dark'));
      await installSyntheticStubs(pPage, seed.top_run_id);
      attachIssueTracker(pPage, issues);
      await signInPage(pPage, origin);

      for (const item of tenPages) {
        await gotoWithRetry(pPage, `${origin}${item.route}`, 25_000, issues);
        await expect(pPage.locator('body')).toContainText(item.readyRe, { timeout: 15_000 });
        if (item.key === '02-chat-rich') {
          await expect(pPage.locator('[data-end-topic-card]').last()).toBeVisible({ timeout: 10_000 });
        }
        await pPage.waitForTimeout(350);
        await waitAllVisibleImagesLoaded(pPage);
        shots.push(await saveShot(pPage, outDir, `dark-phone-${item.key}.png`));
        const c = await auditMutedContrast(pPage, `dark-phone-${item.key}`);
        darkContrast[`phone-${item.key}`] = { checked: c.checked, minRatio: c.minRatio, failCount: c.failures.length };
        if (c.failures.length > 0) {
          faults.push(`R5 L [dark-phone-${item.key} contrast < 4.5]: ${JSON.stringify(c.failures.slice(0, 3))}`);
        }
      }
      observations['dark-contrast-summary'] = darkContrast;

      // Phone tab bar frame RGB = (14, 14, 24)
      await gotoWithRetry(pPage, `${origin}/projects`, 25_000, issues);
      await expect(pPage.locator(`a[data-topic="${seed.top_rich_id}"]`)).toBeVisible({ timeout: 12_000 });
      const tabBarBg = await pPage.locator('nav[data-mobile-tab-bar]').first().evaluate((el) => getComputedStyle(el).backgroundColor);
      observations['dark-phone-tab-bar-bg'] = tabBarBg;
      if (rgbStr(parseRgb(tabBarBg)) !== 'rgb(14, 14, 24)') {
        faults.push(`R5 L [dark phone tab bar]: expected base rgb(14, 14, 24), got ${tabBarBg}`);
      }

      // Check running dot ring on phone topic row (`[data-topic-running]` has dotWell bg-surface = rgb(16, 23, 30)!)
      const runDot = pPage.locator(`[data-flip-id="${seed.top_run_id}"] [data-topic-running]`).first();
      await expect(runDot).toBeVisible({ timeout: 10_000 });
      const runDotWellBg = await runDot.evaluate((el) => getComputedStyle(el).backgroundColor);
      observations['dark-phone-running-dot-ring-bg'] = runDotWellBg;
      if (rgbStr(parseRgb(runDotWellBg)) !== 'rgb(16, 23, 30)') {
        faults.push(`R5 L [dark running dot ring]: expected ring cut-out rgb(16, 23, 30), got ${runDotWellBg}`);
      }

      // Swipe topic row LEFT (uncovers 标为未读) -> measure button bg stands out from row (16, 23, 30) + screenshot
      const rowBg = await pPage.locator(`a[data-topic="${seed.top_rich_id}"]`).first().evaluate((el) => getComputedStyle(el).backgroundColor);
      await pullTopicRowTouch(pPage, `a[data-topic="${seed.top_rich_id}"]`, -100);
      const leftBtnBg = await pPage.locator(`[data-flip-id="${seed.top_rich_id}"] [data-topic-swipe-action][tabindex="0"]`).first().evaluate((el) => {
        const b = el.closest('div');
        return b ? getComputedStyle(b).backgroundColor : getComputedStyle(el).backgroundColor;
      });
      shots.push(await saveShot(pPage, outDir, 'dark-phone-topic-swipe-left.png'));

      // Swipe topic row RIGHT (uncovers 结束) -> measure button bg stands out from row + screenshot
      await pullTopicRowTouch(pPage, `a[data-topic="${seed.top_rich_id}"]`, 100);
      await pullTopicRowTouch(pPage, `a[data-topic="${seed.top_rich_id}"]`, 100);
      const rightBtnBg = await pPage.locator(`[data-flip-id="${seed.top_rich_id}"] [data-topic-swipe-action][tabindex="0"]`).first().evaluate((el) => {
        const b = el.closest('div');
        return b ? getComputedStyle(b).backgroundColor : getComputedStyle(el).backgroundColor;
      });
      shots.push(await saveShot(pPage, outDir, 'dark-phone-topic-swipe-right.png'));
      observations['dark-phone-swipe-bgs'] = { rowBg, leftBtnBg, rightBtnBg };
      if (rgbStr(parseRgb(leftBtnBg)) === rgbStr(parseRgb(rowBg)) || rgbStr(parseRgb(rightBtnBg)) === rgbStr(parseRgb(rowBg))) {
        faults.push(`R5 L [dark phone swipe]: swipe button does not stand out from row: ${JSON.stringify(observations['dark-phone-swipe-bgs'])}`);
      }

      // Open long-press sheet on phone in Dark (contextmenu on TopicRow opens sheet on phone!)
      await pPage.locator(`a[data-topic="${seed.top_rich_id}"]`).first().dispatchEvent('contextmenu');
      await expect(pPage.locator('[data-topic-action]').first()).toBeVisible({ timeout: 8_000 });
      await pPage.waitForTimeout(350);
      shots.push(await saveShot(pPage, outDir, 'dark-phone-long-press-sheet.png'));

      await pPage.close().catch(() => {});
      await ctxDarkPhone.close().catch(() => {});
    }

    // -------------------------------------------------------------------------
    // 3. LIGHT measurement (on rc37_full: save JSON + verify Light renders cleanly;
    //    on rc36_light_compare: compare all 4 Light values against rc37's saved JSON -> MUST BE EQUAL!)
    // -------------------------------------------------------------------------
    const ctxLight = await browser.newContext({ ignoreHTTPSErrors: true, viewport: DESKTOP, colorScheme: 'light' });
    violations.push(...(await installBrowserLoopbackGuard(ctxLight)));
    const lPage = await ctxLight.newPage();
    await lPage.addInitScript(() => window.localStorage.setItem('vibe-remote-theme', 'light'));
    await installSyntheticStubs(lPage);
    attachIssueTracker(lPage, issues);
    await signInPage(lPage, origin);
    await setUiLanguage(lPage, 'zh', harness as unknown as Parameters<typeof setUiLanguage>[2]);
    await gotoWithRetry(lPage, `${origin}/inbox`, 25_000, issues);
    await lPage.waitForTimeout(450);
    const lightTokens = await measureThemeTokens(lPage);
    const lightFour = {
      pageBg: lightTokens.pageBg,
      cardBg: lightTokens.cardBg,
      cardOnCardBg: lightTokens.cardOnCardBg,
      popoverBg: lightTokens.popoverBg,
    };
    observations['light-four'] = lightFour;
    shots.push(await saveShot(lPage, outDir, `light-desk-inbox-${mode}.png`));

    if (mode === 'rc37_full') {
      await writeFile(compareFile, JSON.stringify(lightFour, null, 2), 'utf8');
      await gotoWithRetry(lPage, `${origin}/settings/models`, 25_000, issues);
      await lPage.waitForTimeout(450);
      shots.push(await saveShot(lPage, outDir, 'light-desk-settings-models.png'));
    } else {
      const rc37Light = JSON.parse(await readFile(compareFile, 'utf8')) as typeof lightFour;
      observations['rc37-light-four'] = rc37Light;
      if (JSON.stringify(rc37Light) !== JSON.stringify(lightFour)) {
        faults.push(`R5 L [Light parity rc37 vs rc36]: mismatch! rc37=${JSON.stringify(rc37Light)} vs rc36=${JSON.stringify(lightFour)}`);
      }
    }

    await lPage.close().catch(() => {});
    await ctxLight.close().catch(() => {});
    egress = await assertZeroLoopbackViolations(
      harness as unknown as Parameters<typeof assertZeroLoopbackViolations>[0],
      violations,
    );
    observations['draft-conflict-409-count'] = issues.draftConflict409s?.length ?? 0;
    expect(issues.consoleErrors, `R5 L (${mode}) console errors: ${JSON.stringify(issues.consoleErrors)}`).toEqual([]);
    expect(issues.pageErrors, `R5 L (${mode}) page errors: ${JSON.stringify(issues.pageErrors)}`).toEqual([]);
    expect(issues.httpErrors, `R5 L (${mode}) HTTP errors: ${JSON.stringify(issues.httpErrors)}`).toEqual([]);
    expect(faults, `R5 L (${mode}) faults:\n${faults.join('\n')}`).toEqual([]);
  } finally {
    await harness.controlPost('/__control/standin-release-gate', { cmd: null, hold_after: false }).catch(() => {});
    if (faults.length || issues.httpErrors.length || issues.consoleErrors.length || issues.pageErrors.length) {
      await saveDiagnosticBundle(harness, outDir);
    }
    await writePointReport(outDir, label, engine, { faults, issues, observations, shots, egress });
    await harness.stop();
  }
});
