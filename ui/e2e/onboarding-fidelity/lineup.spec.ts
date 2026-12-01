// The setup lineup in a real browser: Vibey anchors the hub-and-spoke intro and tops the
// stacked assistants list; primary assistants stand in order (Claude Code, Codex, Antigravity)
// with OpenCode folded under "More assistants"; Providers' destination row lists only the
// four Model Hub backends; and the readiness caption never overlaps a card or moves the footer.
// Hermetic: every read is answered here and every write is refused.
import { expect, test, type Page } from '../support/browserTest';
import { PHASES, VIEWPORTS, freezeAt, openOnboarding, openSetup, serveProduct, showMoreAssistants, size } from './support';
import { CONTRACT_VERSION } from '../../src/components/settings/models/types';

const LINEUP = ['vibey', 'claude', 'codex', 'antigravity', 'opencode'];
const STORY_LINEUP = ['vibey', 'claude', 'codex', 'antigravity'];
const HUB_LINEUP = ['vibey', 'claude', 'codex', 'opencode'];
const NATIVE_MODELS: Record<string, string> = {
  claude: 'claude-opus-5-5',
  codex: 'gpt-5.6-sol',
  opencode: 'openai/gpt-5.6-sol',
  antigravity: 'gemini-4-neon',
};

/** Every backend on the Hub with a runnable route, except the built-in one unless it is
 *  given a model. `ready: false` leaves every connection unready, so entry is held and
 *  the caption has something to say. */
async function serveLineup(page: Page, { permitted = true, vibey = null as string | null, ready = true } = {}) {
  const models: Record<string, string> = { ...NATIVE_MODELS, ...(vibey ? { vibey } : {}) };
  const supply = (backend: string) => ({
    backend, cli_present: backend !== 'vibey', mode: 'hub', menu_kind: 'fixed',
    named_agents: [{ name: backend, effective_model_id: models[backend] ?? null, supply_status: models[backend] ? 'ok' : null }],
    catalog_models: models[backend] ? [{ id: models[backend] }] : [],
  });
  const agent = (backend: string) => ({
    id: `${backend}-${backend}`, name: backend, display_name: backend, description: null, backend, model: models[backend] ?? null,
    reasoning_effort: null, enabled: true, archived: false, archived_at: null, source: 'builtin', updated_at: '',
    system_prompt: null, created_at: '', metadata: { builtin_default: true },
  });
  await page.route('**/api/models/agents', (route) => route.fulfill({ json: { ok: true, agents: HUB_LINEUP.map(supply) } }));
  await page.route('**/api/models/agents?**', (route) => route.fulfill({ json: { ok: true, agents: HUB_LINEUP.map(supply) } }));
  await page.route(/\/api\/agents(\?.*)?$/, (route) => route.fulfill({ json: { ok: true, agents: LINEUP.map(agent), default_agent_name: 'claude' } }));
  await page.route(/\/api\/agents\/[a-z]+$/, (route) => {
    const name = new URL(route.request().url()).pathname.split('/').at(-1)!;
    return route.fulfill({ json: { ok: true, agent: agent(name), default_agent_name: 'claude' } });
  });
  await page.route('**/api/models/agents/*/chains', (route) => {
    const backend = new URL(route.request().url()).pathname.split('/')[4];
    const model = models[backend];
    return route.fulfill({ json: { chains: model ? [{
      contract_version: CONTRACT_VERSION, backend, model_id: model, manual_override: null, route_origin: 'automatic',
      current: { source_id: 'src_setup_fixture', model_id: model },
      chain: [{ source_id: 'src_setup_fixture', model_id: model, channel: 'hub', health: 'healthy', runnable: true, reason: null, retry_at: null }],
      supply_state: 'ok',
    }] : [] } });
  });
  const candidate = (id: string) => ({ id, display_name: null, reasoning_efforts: [], origin: 'provider',
    suppliers: [{ source_id: 'src_setup_fixture', source_name: 'OpenAI', model_id: id }] });
  await page.route('**/api/models/agents/vibey/models/candidates', (route) => route.fulfill({ json: { candidates: {
    builtin: [], providers: ['gpt-5.6-sol', 'gpt-5.6-mini', 'gpt-5.6-nano', 'gpt-5.6-pro'].map(candidate), in_list: [],
  } } }));
  await page.route('**/api/backend/*/connection', (route) => {
    const backend = new URL(route.request().url()).pathname.split('/').at(-2)!;
    const isDirect = backend === 'antigravity';
    return route.fulfill({ json: {
      ok: true, backend, installed: true, enabled: true,
      auth: isDirect ? 'none' : 'api_key', application: 'applied', ready: !isDirect && ready,
      entry_eligible: !isDirect && ready, supply_mode: isDirect ? 'direct' : 'hub',
    } });
  });
  await page.route('**/api/opencode/permission-status', (route) => route.fulfill({ json: { ok: true, permission_allowed: permitted } }));
}

type Box = { x: number; y: number; width: number; height: number };
const boxes = (page: Page, selector: string): Promise<Box[]> => page.locator(selector).evaluateAll((nodes) =>
  nodes.map((node) => { const { x, y, width, height } = node.getBoundingClientRect(); return { x, y, width, height }; }));
/** Where the action sits in the shell's own scroll space: a click Playwright makes may
 *  scroll the shell, and that moves the viewport, not the layout. */
const actionTop = (page: Page) => page.locator('.onboarding-primary-action').evaluate((node) =>
  node.getBoundingClientRect().top + (node.closest('.onboarding-shell') as HTMLElement).scrollTop);
const overlaps = (a: Box, b: Box) => a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;

test('the lineup keeps Proposal A order, hub-and-spoke intro, 4-tile Hub destinations, and reversible fold', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await serveProduct(page);
  await serveLineup(page, { vibey: 'gpt-5.6-sol' });
  await openOnboarding(page);
  await freezeAt(page, PHASES['codex-working']);

  // Intro: Vibey hub on left, primary 3 spokes stacked on right, OpenCode quiet overflow below.
  expect(await page.locator('.onboarding-collaboration-card').evaluateAll((nodes) => nodes.map((node) => node.getAttribute('data-backend'))))
    .toEqual(STORY_LINEUP);
  const introBoxes = await boxes(page, '.onboarding-collaboration-card');
  // Vibey stands to the left of the stacked spokes; spokes stack strictly top-to-bottom.
  for (const spoke of introBoxes.slice(1)) {
    expect(introBoxes[0].x + introBoxes[0].width).toBeLessThan(spoke.x);
  }
  expect(introBoxes[1].y).toBeLessThan(introBoxes[2].y);
  expect(introBoxes[2].y).toBeLessThan(introBoxes[3].y);
  await expect(page.locator('.onboarding-collaboration-overflow')).toContainText('OpenCode');

  const introAction = (await boxes(page, '.onboarding-primary-action'))[0];
  expect(introAction.x + introAction.width / 2).toBeCloseTo(720, 0);

  // Assistants (folded default): Vibey + primary 3 in order; OpenCode folded behind More assistants.
  await openSetup(page, 'en', { keepFolded: true });
  await page.clock.runFor(2000);
  const vibey = page.locator('.onboarding-assistant[data-backend="vibey"]');
  await expect(vibey.getByRole('button', { name: /Default model for Vibey/ })).toContainText('gpt-5.6-sol');
  expect(await page.locator('[data-setup-screen="assistants"] .onboarding-assistant').evaluateAll((nodes) =>
    nodes.map((node) => node.getAttribute('data-backend')))).toEqual(STORY_LINEUP);
  // Primary CTA stays on the exact vertical anchor across steps (no step-to-step jump).
  const assistantsAction = (await boxes(page, '.onboarding-primary-action'))[0];
  expect(Math.abs(assistantsAction.y - introAction.y)).toBeLessThanOrEqual(1);

  // Unfolding grows strictly downward without sliding the heading or trigger up under the pointer.
  const headingBeforeFold = (await boxes(page, '[data-setup-screen="assistants"] .onboarding-heading'))[0];
  const triggerBeforeFold = (await boxes(page, '.onboarding-more-trigger'))[0];
  await showMoreAssistants(page, 'en');
  expect(await page.locator('[data-setup-screen="assistants"] .onboarding-assistant').evaluateAll((nodes) =>
    nodes.map((node) => node.getAttribute('data-backend')))).toEqual(LINEUP);
  const headingAfterFold = (await boxes(page, '[data-setup-screen="assistants"] .onboarding-heading'))[0];
  const triggerAfterFold = (await boxes(page, '.onboarding-more-trigger'))[0];
  expect(Math.abs(headingAfterFold.y - headingBeforeFold.y)).toBeLessThanOrEqual(1);
  expect(Math.abs(triggerAfterFold.y - triggerBeforeFold.y)).toBeLessThanOrEqual(1);
  const assistantBoxes = await boxes(page, '[data-setup-screen="assistants"] .onboarding-assistant');
  for (let i = 1; i < assistantBoxes.length; i += 1) {
    expect(assistantBoxes[i - 1].y).toBeLessThan(assistantBoxes[i].y);
  }
  await page.getByRole('button', { name: 'Hide more assistants' }).click();
  await page.locator('.onboarding-more-panel').evaluate((node) =>
    Promise.all(node.getAnimations({ subtree: true }).map((animation) => animation.finished.catch(() => null))),
  );
  await page.clock.runFor(450);
  expect(await page.locator('[data-setup-screen="assistants"] .onboarding-assistant').evaluateAll((nodes) =>
    nodes.map((node) => node.getAttribute('data-backend')))).toEqual(STORY_LINEUP);

  // Providers destinations: truthful 4-tile Model Hub bar (no Antigravity), Built-in on Vibey.
  await page.getByRole('button', { name: 'Back to providers' }).click();
  await page.clock.runFor(950);
  const providersAction = (await boxes(page, '.onboarding-primary-action'))[0];
  expect(Math.abs(providersAction.y - introAction.y)).toBeLessThanOrEqual(1);
  expect(await page.locator('[data-setup-screen="providers"] .setup-destination').evaluateAll((nodes) =>
    nodes.map((node) => node.getAttribute('data-backend')))).toEqual(HUB_LINEUP);
  await expect(page.locator('.setup-destination').first()).toContainText('Built-in');
});

/**
 * On desktop viewports the coordinator's plan wears each primary assistant's mark and no
 * skeleton row is clipped by its card; on phones the decorative skeletons stay folded away
 * so the intro fits cleanly above the pinned action bar.
 */
for (const viewport of VIEWPORTS) {
  test(`${size(viewport)}: the intro plan wears each primary mark and nothing clips`, async ({ page }) => {
    await page.setViewportSize(viewport);
    const denied = await serveProduct(page);
    await openOnboarding(page, { lang: 'zh' });
    await freezeAt(page, PHASES['tests-running']);

    const marks = await page.locator('.onboarding-collaboration-card').evaluateAll((cards) => {
      const mark = (node: Element | null) => node?.querySelector('svg path')?.getAttribute('d') ?? null;
      const plan = [...cards[0].querySelectorAll('.onboarding-handoff-row')];
      return {
        plan: plan.map((row) => mark(row.querySelector('.onboarding-handoff-mark'))),
        cards: cards.slice(1).map((card) => mark(card.querySelector('.onboarding-card-logo'))),
        text: plan.map((row) => row.textContent?.trim() ?? ''),
      };
    });
    expect(marks.plan).toEqual(marks.cards);
    expect(marks.plan.every(Boolean)).toBe(true);
    expect(marks.text.every((text) => text === '')).toBe(true);

    if (viewport.width >= 760) {
      const clipped = await page.locator('.onboarding-collaboration-card').evaluateAll((cards) => cards.flatMap((card) =>
        [...card.querySelectorAll('.onboarding-skeleton > *')].flatMap((row, index) => {
          const box = row.getBoundingClientRect();
          if (box.width === 0 && box.height === 0) return [];
          const cuts: string[] = [];
          for (let node = row.parentElement; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            const edge = node.getBoundingClientRect();
            const inner = {
              left: edge.left + parseFloat(style.borderLeftWidth), right: edge.right - parseFloat(style.borderRightWidth),
              top: edge.top + parseFloat(style.borderTopWidth), bottom: edge.bottom - parseFloat(style.borderBottomWidth),
            };
            if (style.overflowX !== 'visible' && (box.left < inner.left - 0.5 || box.right > inner.right + 0.5)) cuts.push('x');
            if (style.overflowY !== 'visible' && (box.top < inner.top - 0.5 || box.bottom > inner.bottom + 0.5)) cuts.push('y');
            if (node === card) break;
          }
          return cuts.length ? [`${card.getAttribute('data-backend')} row ${index + 1}: ${cuts.join('')}`] : [];
        })));
      expect(clipped).toEqual([]);
    }
    expect(denied).toEqual([]);
  });
}

/**
 * The caption is in flow under the grouped list and OpenCode asks for its permission in
 * its own row, so nothing overlaps any row or footer at any viewport.
 */
for (const [width, height] of [[1200, 800], [1440, 900], [1920, 1080], [1280, 1024], [1024, 768], [800, 1000], [390, 844]] as const) {
  for (const state of ['held', 'ready'] as const) {
    test(`${width}x${height} ${state}: the caption is in flow under the cards, and the footer never overlaps`, async ({ page }) => {
      await page.setViewportSize({ width, height });
      await serveProduct(page);
      await serveLineup(page, state === 'held' ? { permitted: false, ready: false } : { permitted: false, vibey: 'gpt-5.6-sol' });
      await openOnboarding(page);
      await freezeAt(page, PHASES['codex-working']);
      await openSetup(page, 'en');
      await page.clock.runFor(2000);
      const opencode = page.locator('.onboarding-assistant[data-backend="opencode"]');
      await expect(opencode.getByRole('button', { name: 'Allow tool calls' })).toBeVisible();
      const caption = page.locator('[data-setup-screen="assistants"] .onboarding-setup-aside');
      if (state === 'held') {
        await expect(page.locator('.onboarding-assistant[data-backend="vibey"] .onboarding-model-offer')).toBeVisible();
        await expect(caption).toContainText('Pick a model for Vibey');
      }
      const phone = width < 760;
      if (phone) {
        await page.locator('.onboarding-shell').evaluate((node) => { node.scrollTop = node.scrollHeight; });
      }
      const captionBox = (await boxes(page, '[data-setup-screen="assistants"] .onboarding-setup-aside'))[0];
      const footer = (await boxes(page, '.onboarding-setup-footer'))[0];
      for (const card of await boxes(page, '[data-setup-screen="assistants"] .onboarding-assistant')) {
        expect(overlaps(card, captionBox)).toBe(false);
      }
      expect(overlaps(footer, captionBox)).toBe(false);
      if (phone) expect(Math.abs(footer.y + footer.height - height)).toBeLessThanOrEqual(1);
    });
  }
}

/** OpenCode's permission write, held open so the row's loading, refusal and success are
 *  three observable moments rather than one settled render. */
async function deferredPermission(page: Page) {
  const waiting: (() => void)[] = [];
  let failing = true;
  await page.route('**/api/opencode/setup-permission', async (route) => {
    await new Promise<void>((resolve) => { waiting.push(resolve); });
    return route.fulfill({ json: failing
      ? { ok: false, message: 'opencode.json could not be written: the configuration directory is owned by another user', config_path: '/fixture/opencode.json' }
      : { ok: true, message: 'Allowed', config_path: '/fixture/opencode.json' } });
  });
  return {
    settle: async () => { await expect.poll(() => waiting.length).toBeGreaterThan(0); waiting.shift()!(); },
    succeed: () => { failing = false; },
  };
}

for (const [width, height] of [[1366, 768], [1920, 1080]] as const) {
  test(`${width}x${height}: OpenCode asks for its permission in its row, and the pair holds through the write`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    await serveProduct(page);
    await serveLineup(page, { permitted: false });
    const permission = await deferredPermission(page);
    await openOnboarding(page);
    await openSetup(page, 'en');
    await page.clock.runFor(2000);
    const card = page.locator('.onboarding-assistant[data-backend="opencode"]');
    await expect(card.getByText('OpenCode stops to approve every tool call')).toBeVisible();
    const allow = card.getByRole('button', { name: 'Allow tool calls' });
    const initialAction = await actionTop(page);
    const holds = async () => {
      expect(await actionTop(page)).toBeCloseTo(initialAction, 0);
      const caption = (await boxes(page, '[data-setup-screen="assistants"] .onboarding-setup-aside'))[0];
      for (const one of await boxes(page, '[data-setup-screen="assistants"] .onboarding-assistant')) {
        expect(overlaps(one, caption)).toBe(false);
      }
    };
    await holds();
    await allow.click();
    await expect(allow).toBeDisabled();
    await holds();
    await permission.settle();
    const refusal = card.locator('details.onboarding-assistant-note');
    await expect(refusal).toContainText('Could not allow tool calls');
    await holds();
    permission.succeed();
    await allow.click();
    await permission.settle();
    await expect(allow).toHaveCount(0);
    await expect(refusal).toHaveCount(0);
    await holds();
  });
}
