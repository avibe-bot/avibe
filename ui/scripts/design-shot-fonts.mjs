// Verify that the browser has loaded and actually renders distinct bold/semibold
// font weights before design frames are captured.
//
// `document.fonts.check()` alone returns `true` for system fonts (no `@font-face`
// rules), even when a minimal Linux container lacks bold faces and silently
// collapses `font-semibold` (600) and `font-bold` (700) to regular (400).
// Measuring rendered glyph ink on an offscreen canvas catches both missing
// `@font-face` loads and missing/collapsed system font weights.

export const REQUIRED_HEADING_WEIGHTS = [600, 700];
export const MIN_WEIGHT_INK_RATIO = 1.05;

export function fontWeightSamplesForLang(lang) {
  const samples = [
    { label: 'Latin', text: 'Hamburgefonts 0123' },
  ];
  if (lang === 'zh') {
    samples.push({ label: 'CJK', text: '版本与更新设备后端' });
  }
  return samples;
}

/**
 * Evaluate measurements gathered inside Chromium for one or more script samples.
 * Throws a descriptive Error if `document.fonts.check` failed, glyphs rendered
 * empty, or any required heading weight collapsed to regular (400).
 */
export function validateFontWeightMeasurements(measurements, requiredWeights = REQUIRED_HEADING_WEIGHTS) {
  if (!Array.isArray(measurements) || measurements.length === 0) {
    throw new Error('Font weight verification produced no measurements');
  }
  const failures = [];
  for (const entry of measurements) {
    const { label, fontFamily, checks = {}, ink = {} } = entry;
    const baseInk = Number(ink[400] ?? 0);
    if (!Number.isFinite(baseInk) || baseInk <= 0) {
      failures.push(`${label} (font-family: ${fontFamily}): regular weight 400 rendered no visible glyphs (ink=${ink[400]})`);
      continue;
    }
    for (const weight of [400, ...requiredWeights]) {
      if (checks[weight] === false) {
        failures.push(`${label} (font-family: ${fontFamily}): document.fonts.check failed for weight ${weight}`);
      }
    }
    for (const weight of requiredWeights) {
      const weightInk = Number(ink[weight] ?? 0);
      if (!Number.isFinite(weightInk) || weightInk <= baseInk * MIN_WEIGHT_INK_RATIO) {
        const ratio = baseInk > 0 && Number.isFinite(weightInk) ? (weightInk / baseInk).toFixed(3) : 'NaN';
        failures.push(
          `${label} (font-family: ${fontFamily}): weight ${weight} collapsed toward regular 400 `
          + `(ink=${weightInk} vs regular=${baseInk}, ratio=${ratio}, need >${MIN_WEIGHT_INK_RATIO})`,
        );
      }
    }
  }
  if (failures.length > 0) {
    throw new Error(`Design font weight check failed:\n- ${failures.join('\n- ')}`);
  }
}

/**
 * Wait for `document.fonts.ready` and verify that heading weights (600, 700)
 * are available and render strictly heavier than regular (400) in Chromium.
 */
export async function assertPageFontWeights(page, lang, requiredWeights = REQUIRED_HEADING_WEIGHTS) {
  const samples = fontWeightSamplesForLang(lang);
  const measurements = await page.evaluate(async ({ samples, requiredWeights }) => {
    await document.fonts.ready;
    const fontFamily = getComputedStyle(document.body).fontFamily || 'sans-serif';
    const canvas = document.createElement('canvas');
    canvas.width = 640;
    canvas.height = 80;
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    if (!ctx) throw new Error('2D canvas context unavailable for font weight check');

    const measureInk = (weight, text) => {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.fillStyle = '#000000';
      ctx.textBaseline = 'alphabetic';
      ctx.font = `${weight} 32px ${fontFamily}`;
      ctx.fillText(text, 8, 52);
      const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
      let alphaSum = 0;
      for (let i = 3; i < data.length; i += 4) alphaSum += data[i];
      return alphaSum;
    };

    const allWeights = [400, ...requiredWeights];
    return samples.map(({ label, text }) => {
      const checks = {};
      const ink = {};
      for (const weight of allWeights) {
        checks[weight] = document.fonts.check(`${weight} 16px ${fontFamily}`, text);
        ink[weight] = measureInk(weight, text);
      }
      return { label, fontFamily, checks, ink };
    });
  }, { samples, requiredWeights });

  validateFontWeightMeasurements(measurements, requiredWeights);
  return measurements;
}
