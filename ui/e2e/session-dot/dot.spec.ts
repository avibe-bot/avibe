import { expect, test, type Locator, type Page } from '@playwright/test';

/**
 * The two claims the owner made, measured in a browser rather than inferred
 * from class names: a running session's dot keeps pulsing, and selecting a row
 * does not move its dot or its name.
 *
 * The alignment half needs a browser specifically. At the base commit the row
 * carried both an unconditional 26px left padding and a selected-only 24px one
 * meant to pay for the 2px accent border. Two utilities of equal specificity are
 * resolved by their order in the generated stylesheet, not by the order of the
 * class string, so reading the source cannot tell you which one applied — only
 * the computed box can.
 */

const RUNNING = '实例描述字段：实现';
const RUNNING_SIBLING = '第二个运行中的会话';
const IDLE = '修复组织成员 Model';
const FAILED = '失败的会话';
const READONLY_RUNNING = '只读运行中的会话';
const WRITABLE_PROJECT = '可写项目';
const READONLY_PROJECT = '只读项目';

/** Whichever of the two session surfaces this project's viewport renders. */
const surface = (page: Page) =>
  page.getByTestId('desktop-tree').or(page.getByTestId('mobile-tree')).filter({ visible: true });

/** The row container (`div[data-topic]` on desktop, `a[data-topic]` on mobile). */
const rowOf = (page: Page, title: string) =>
  surface(page).locator('[data-topic]').filter({ hasText: title }).first();

/** The row's own navigation control (inner `<button>` on desktop, the `<Link>` itself on mobile). */
const rowButton = (page: Page, title: string) =>
  surface(page).locator('a[data-topic], div[data-topic] > button').filter({ hasText: title }).first();

/** The TopicFace container inside a row (fixed width; holds the avatar and status mark). */
const faceOf = (row: Locator) => row.locator('span[aria-hidden="true"]').first();
/** The pulsing ring on a running TopicFace, and the solid status dot beside it. */
const pingOf = (row: Locator) => row.locator('[data-topic-running] .animate-ping').first();
const solidDotOf = (row: Locator) =>
  row.locator('[data-topic-running] span.relative.block, [data-topic-failed] span.relative.block').first();
const labelOf = (row: Locator, title: string) => row.getByText(title, { exact: true });

const expectSelectedRow = async (row: Locator) => {
  await expect(row).toHaveClass(/\bsession-row-selected\b/);
  await expect(row).not.toHaveCSS('background-image', 'none');
  await expect(row).not.toHaveCSS('box-shadow', 'none');
};

const expectUnselectedRow = async (row: Locator) => {
  await expect(row).not.toHaveClass(/\bsession-row-selected\b/);
  await expect(row).toHaveCSS('background-image', 'none');
  await expect(row).toHaveCSS('box-shadow', 'none');
};

const expand = async (page: Page, project: string) => {
  await surface(page).getByText(project, { exact: true }).click();
};

const boxOf = async (locator: Locator, what: string) => {
  const box = await locator.boundingBox();
  expect(box, `${what} should be laid out`).not.toBeNull();
  return box!;
};

/** What the user sees line up (or not): the face's centre and the name's left edge. */
const geometry = async (page: Page, title: string) => {
  const button = rowButton(page, title);
  const face = await boxOf(faceOf(button), `${title} face`);
  const label = await boxOf(labelOf(button, title), `${title} name`);
  return { dotCentreX: face.x + face.width / 2, nameLeft: label.x };
};

/**
 * Reads the running ping's real CSS animation, then walks its timeline by hand to sample
 * the whole cycle — including a second and third period, which is what "keeps
 * blinking" and "never disappears" actually mean.
 */
const motionOf = (el: Locator) =>
  el.evaluate((node) => {
    const animations = node.getAnimations().filter((a): a is CSSAnimation => 'animationName' in a);
    if (animations.length === 0) return { animated: false as const };
    const [animation] = animations;
    const timing = animation.effect?.getTiming();
    animation.pause();
    const opacityAt: Record<string, number> = {};
    for (const ms of [0, 250, 500, 750, 1000, 1750, 2000]) {
      animation.currentTime = ms;
      opacityAt[String(ms)] = Number(getComputedStyle(node).opacity);
    }
    animation.play();
    return {
      animated: true as const,
      name: animation.animationName,
      durationMs: typeof timing?.duration === 'number' ? timing.duration : null,
      endless: timing?.iterations === Infinity,
      opacityAt,
    };
  });

/** Untouched wall-clock evidence that the declared animation is really running. */
const opacityOf = (el: Locator) => el.evaluate((node) => Number(getComputedStyle(node).opacity));

const expectContinuousPing = (motion: Awaited<ReturnType<typeof motionOf>>) => {
  expect(motion.animated, 'the running mark should carry a CSS animation').toBe(true);
  if (!motion.animated) return;
  expect(motion.name).toBe('ping');
  expect(motion.durationMs).toBe(1000);
  expect(motion.endless, 'the ping should not stop on its own').toBe(true);
  // Cycle boundaries: lit at period starts (0, 1000, 2000), faded by 75% (750, 1750).
  expect(motion.opacityAt['0']).toBeGreaterThan(0.5);
  expect(motion.opacityAt['750']).toBeLessThan(0.1);
  expect(motion.opacityAt['1000']).toBeGreaterThan(0.5);
  expect(motion.opacityAt['1750']).toBeLessThan(0.1);
  expect(motion.opacityAt['2000']).toBeGreaterThan(0.5);
};

test.beforeEach(async ({ page }) => {
  await page.goto('/e2e/session-dot/fixture.html');
  await expect(surface(page).getByText(WRITABLE_PROJECT, { exact: true })).toBeVisible();
  await expand(page, WRITABLE_PROJECT);
  await expect(surface(page).getByText(RUNNING, { exact: true })).toBeVisible();
});

test('a running session keeps pulsing and an idle or failed one stays still', async ({ page }) => {
  const ping = pingOf(rowButton(page, RUNNING));
  expectContinuousPing(await motionOf(ping));

  // The same claim without touching the timeline: left alone, the ping's opacity
  // moves across its 1s cycle on its own.
  const samples: number[] = [];
  for (let i = 0; i < 4; i += 1) {
    samples.push(await opacityOf(ping));
    if (i < 3) await page.waitForTimeout(220);
  }
  expect(Math.max(...samples) - Math.min(...samples), 'the ping should visibly change on its own').toBeGreaterThan(0.2);

  await expect(rowButton(page, IDLE).locator('[data-topic-running], [data-topic-failed]')).toHaveCount(0);
  await expect(rowButton(page, FAILED).locator('[data-topic-failed]')).toBeVisible();
  await expect(pingOf(rowButton(page, FAILED))).toHaveCount(0);
  expect((await motionOf(solidDotOf(rowButton(page, FAILED)))).animated, `${FAILED} should not pulse`).toBe(false);
});

test('the pulse follows the runtime status alone, not selection or the surface', async ({ page }) => {
  // Selecting the row must neither start nor stop the motion.
  await rowButton(page, IDLE).click();
  await expect(pingOf(rowButton(page, IDLE))).toHaveCount(0);
  expectContinuousPing(await motionOf(pingOf(rowButton(page, RUNNING))));

  await rowButton(page, RUNNING).click();
  expectContinuousPing(await motionOf(pingOf(rowButton(page, RUNNING))));

  // A read-only project's rows carry the same mark.
  await expand(page, READONLY_PROJECT);
  await expect(surface(page).getByText(READONLY_RUNNING, { exact: true })).toBeVisible();
  expectContinuousPing(await motionOf(pingOf(rowButton(page, READONLY_RUNNING))));
});

test('a live status change starts and stops the pulse without a reload', async ({ page }) => {
  const runningRow = rowButton(page, RUNNING);
  expect((await motionOf(pingOf(runningRow))).animated).toBe(true);

  await page.evaluate((id) => window.setSessionStatus(id, 'idle'), 'writable-running');
  await expect(pingOf(runningRow)).toHaveCount(0);

  await page.evaluate((id) => window.setSessionStatus(id, 'running'), 'writable-idle');
  const revived = pingOf(rowButton(page, IDLE));
  await expect(revived).toBeAttached();
  expectContinuousPing(await motionOf(revived));
});

test('reduced motion keeps the static status dot', async ({ page }) => {
  const runningRow = rowButton(page, RUNNING);
  const ping = pingOf(runningRow);
  const dot = solidDotOf(runningRow);
  expect((await motionOf(ping)).animated, 'the mark pulses before the preference changes').toBe(true);
  const lit = await dot.evaluate((el) => getComputedStyle(el).backgroundColor);

  await page.emulateMedia({ reducedMotion: 'reduce' });

  expect((await motionOf(ping)).animated, 'reduced motion should not animate').toBe(false);
  expect(await opacityOf(dot), 'the static dot stays fully lit').toBeCloseTo(1, 2);
  expect((await boxOf(dot, 'reduced-motion dot')).width).toBeGreaterThan(0);
  // Same green, same size: reduced motion drops the animation, not the status.
  await expect(dot).toHaveCSS('background-color', lit);
  expect(lit).not.toBe('rgba(0, 0, 0, 0)');
});

test.describe('desktop row alignment', () => {
  test.skip(({ isMobile }) => Boolean(isMobile), 'the selected-row accent is a desktop-tree affordance');

  test('selecting a row leaves its dot and name where they were', async ({ page }) => {
    // The localized status description survives on the row for assistive tech.
    await expect(rowButton(page, RUNNING).locator('.sr-only')).toHaveText('Running');
    await expect(rowButton(page, IDLE).locator('.sr-only')).toHaveCount(0);
    await expect(rowButton(page, FAILED).locator('.sr-only')).toHaveText('Last turn failed');

    const before = await geometry(page, RUNNING);
    const sibling = await geometry(page, RUNNING_SIBLING);
    expect(before.dotCentreX).toBeCloseTo(sibling.dotCentreX, 1);
    expect(before.nameLeft).toBeCloseTo(sibling.nameLeft, 1);

    await rowButton(page, RUNNING).click();
    // The row really is selected: the mint veil gradient and inset hairline rim are active.
    await expectSelectedRow(rowOf(page, RUNNING));

    const selected = await geometry(page, RUNNING);
    expect(selected.dotCentreX, 'the selected face must not shift right').toBeCloseTo(before.dotCentreX, 1);
    expect(selected.nameLeft, 'the selected name must not shift right').toBeCloseTo(before.nameLeft, 1);
    // ... and against the row beside it, which is what the user compares it to.
    expect(selected.dotCentreX).toBeCloseTo((await geometry(page, RUNNING_SIBLING)).dotCentreX, 1);
    expect(selected.nameLeft).toBeCloseTo((await geometry(page, RUNNING_SIBLING)).nameLeft, 1);
  });

  test('moving the selection does not move either row', async ({ page }) => {
    await rowButton(page, RUNNING).click();
    const firstSelected = await geometry(page, RUNNING);
    const firstUnselected = await geometry(page, IDLE);

    await rowButton(page, IDLE).click();
    await expectSelectedRow(rowOf(page, IDLE));
    await expectUnselectedRow(rowOf(page, RUNNING));

    // Each row's geometry is the same as it was in the opposite selection state.
    expect((await geometry(page, RUNNING)).dotCentreX).toBeCloseTo(firstSelected.dotCentreX, 1);
    expect((await geometry(page, RUNNING)).nameLeft).toBeCloseTo(firstSelected.nameLeft, 1);
    expect((await geometry(page, IDLE)).dotCentreX).toBeCloseTo(firstUnselected.dotCentreX, 1);
    expect((await geometry(page, IDLE)).nameLeft).toBeCloseTo(firstUnselected.nameLeft, 1);
  });

  test('a read-only row and a row being renamed keep the same indent', async ({ page }) => {
    await expand(page, READONLY_PROJECT);
    await expect(surface(page).getByText(READONLY_RUNNING, { exact: true })).toBeVisible();

    const writable = await geometry(page, RUNNING);
    const readOnly = await geometry(page, READONLY_RUNNING);
    expect(readOnly.dotCentreX, 'a read-only row is indented like a writable one').toBeCloseTo(writable.dotCentreX, 1);
    expect(readOnly.nameLeft).toBeCloseTo(writable.nameLeft, 1);

    // The action rail only exists where metadata is writable, and that is a
    // right-hand affordance: it must not change the left indent either way.
    await expect(rowOf(page, RUNNING).getByRole('button', { name: 'Conversation actions' })).toBeAttached();
    await expect(rowOf(page, READONLY_RUNNING).getByRole('button', { name: 'Conversation actions' })).toHaveCount(0);

    // Selecting a read-only row has to hold the indent too — it has no action
    // rail, so it is the row where a right-hand compensation would show up.
    await rowButton(page, READONLY_RUNNING).click();
    await expectSelectedRow(rowOf(page, READONLY_RUNNING));
    const readOnlySelected = await geometry(page, READONLY_RUNNING);
    expect(readOnlySelected.dotCentreX, 'a selected read-only face must not shift').toBeCloseTo(readOnly.dotCentreX, 1);
    expect(readOnlySelected.nameLeft).toBeCloseTo(readOnly.nameLeft, 1);
    expect(readOnlySelected.dotCentreX).toBeCloseTo(writable.dotCentreX, 1);

    // Inline rename replaces the row, accent and all, so the strict case is a
    // SELECTED row: the face has to stay put while the user types.
    await rowButton(page, RUNNING).click();
    await expectSelectedRow(rowOf(page, RUNNING));
    const faceBefore = await boxOf(faceOf(rowButton(page, RUNNING)), 'face before rename');
    await rowOf(page, RUNNING).click({ button: 'right' });
    await page.getByRole('group', { name: 'Conversation actions' }).getByRole('button', { name: 'Rename' }).click();
    const renameRow = surface(page).locator('[data-topic="writable-running"]:has(input)').first();
    await expect(renameRow.getByPlaceholder('Topic name')).toBeVisible();
    const renameFace = await boxOf(faceOf(renameRow), 'face while renaming');
    expect(renameFace.x + renameFace.width / 2).toBeCloseTo(faceBefore.x + faceBefore.width / 2, 1);
    await page.keyboard.press('Escape');
  });
});
