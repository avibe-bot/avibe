import { describe, expect, it } from 'vitest';

import { atLeast, axisFormatter, axisScale, cooldownEtaMinutes, formatCost, formatCount, formatDayTime, formatNameList, formatPercent, formatSmallUsd, formatTokensCompact, formatUsd, shortCountFormatter, shortUsdFormatter } from './format';

describe('formatCount', () => {
  it('groups so a figure can be read against a vendor console', () => {
    expect(formatCount(2_968_500, 'en-US')).toBe('2,968,500');
    expect(formatCount(2_968_500, 'zh-CN')).toBe('2,968,500');
  });

  it('leaves a small count ungrouped', () => {
    expect(formatCount(0, 'en-US')).toBe('0');
    expect(formatCount(12, 'en-US')).toBe('12');
  });

  // A token count is a count: rounding it up, or rendering a negative one, would
  // put a claim on screen the ledger never made.
  it('never renders a fractional or negative count', () => {
    expect(formatCount(12.9, 'en-US')).toBe('12');
    expect(formatCount(-5, 'en-US')).toBe('0');
  });
});

describe('short figures', () => {
  it('keeps a count whole below a million, then uses the large units of the reader', () => {
    const zh = shortCountFormatter('zh');
    const en = shortCountFormatter('en');
    expect([0, 34_567, 999_999].map(zh)).toEqual(['0', '34,567', '999,999']);
    expect([1_250_000, 45_678_901, 654_321_000, 12_345_678_901].map(zh)).toEqual(['125万', '4568万', '6.5亿', '123.5亿']);
    expect([1_250_000, 45_678_901, 654_321_000, 12_345_678_901].map(en)).toEqual(['1.3M', '45.7M', '654.3M', '12.3B']);
  });

  it('never rounds dollars up, so a floor stays a floor', () => {
    const usd = shortUsdFormatter('en');
    expect([0, 0.004, 825.39, 6_543.94, 1_299_999].map(usd)).toEqual(['$0.00', '<$0.01', '$825.39', '$6,543', '$1.2M']);
    expect(usd(1_290_000_000)).toBe('$1.2B');
    expect([6_543.94, 1_299_999, 129_000_000].map(shortUsdFormatter('zh'))).toEqual(['$6,543', '$129.9万', '$1.2亿']);
  });
});

describe('axisScale', () => {
  it.each([
    [1, true, [0, 1, 2, 3, 4]],
    [5, true, [0, 2, 4, 6, 8]],
    [180, true, [0, 50, 100, 150, 200]],
    [1_234_000_000, true, [0, 4e8, 8e8, 12e8, 16e8]],
    [1, false, [0, 0.25, 0.5, 0.75, 1]],
    [506.2, false, [0, 150, 300, 450, 600]],
  ])('reaches %s in four equal round steps', (max, whole, steps) => {
    expect(axisScale(max, whole)).toEqual(steps);
  });

  it('labels every step it can choose exactly and shortly', () => {
    for (const locale of ['zh', 'en']) {
      for (let exponent = 0; exponent < 12; exponent += 1) {
        for (const lead of [1, 1.3, 1.9, 2.4, 3.3, 4.7, 5.9, 7.6, 9.9]) {
          const steps = axisScale(lead * 10 ** exponent, true);
          expect(steps[4]).toBeGreaterThanOrEqual(lead * 10 ** exponent);
          const labels = steps.map(axisFormatter(locale, false));
          expect(new Set(labels).size).toBe(5);
          labels.forEach((label, index) => {
            const unit = { K: 1e3, M: 1e6, B: 1e9, T: 1e12, 万: 1e4, 亿: 1e8, 万亿: 1e12 }[label.replace(/[\d.,]/g, '')] ?? 1;
            expect(Number(label.replace(/[^\d.]/g, '')) * unit).toBeCloseTo(steps[index], 0);
          });
        }
      }
    }
  });

  it('labels dollars with cents only where the step has them', () => {
    expect(axisScale(1, false).map(axisFormatter('en', true))).toEqual(['$0', '$0.25', '$0.50', '$0.75', '$1']);
    expect(axisScale(52_000, false).map(axisFormatter('en', true))).toEqual(['$0', '$15K', '$30K', '$45K', '$60K']);
  });
});

describe('formatTokensCompact', () => {
  // The property: every window renders as the K/M figure the model is published
  // under — never grouped, never fractional, and never in a unit (万) no
  // provider's model card uses.
  it('renders the published K/M figure', () => {
    for (const value of [128_000, 163_840, 200_000, 1_047_576]) {
      expect(formatTokensCompact(value)).toMatch(/^\d+[KM]$/);
    }
    expect(formatTokensCompact(128_000)).toBe('128K');
    expect(formatTokensCompact(1_000_000)).toBe('1M');
  });

  it('renders nothing for a window nobody stated', () => {
    expect(formatTokensCompact(null)).toBe('');
    expect(formatTokensCompact(0)).toBe('');
  });
});

describe('formatPercent', () => {
  it('renders a share as whole percent', () => {
    expect(formatPercent(0, 'en-US')).toBe('0%');
    expect(formatPercent(0.647, 'en-US')).toBe('65%');
    expect(formatPercent(1, 'en-US')).toBe('100%');
  });
});

describe('formatDayTime', () => {
  it('keeps the day and the minute of the instant it was given', () => {
    // Fixed as an offset-bearing stamp so the assertion is about the formatter
    // rather than about the machine the test happens to run on.
    const rendered = formatDayTime('2026-08-18T03:14:00+00:00', 'en-US');
    const local = new Date('2026-08-18T03:14:00+00:00');
    expect(rendered).toContain(String(local.getDate()));
    expect(rendered).toContain(String(local.getMinutes()).padStart(2, '0'));
  });

  it('renders an unparseable stamp verbatim rather than inventing a time', () => {
    expect(formatDayTime('never', 'en-US')).toBe('never');
    expect(formatDayTime('', 'en-US')).toBe('');
  });
});

describe('formatNameList', () => {
  it('separates with the punctuation of the reader', () => {
    expect(formatNameList(['agent-a', 'agent-b'], 'zh')).toBe('agent-a、agent-b');
    expect(formatNameList(['agent-a', 'agent-b'], 'en')).toBe('agent-a, agent-b');
  });

  it('works from regional locale tags', () => {
    expect(formatNameList(['a', 'b'], 'zh-CN')).toBe('a、b');
    expect(formatNameList(['a', 'b'], 'en-US')).toBe('a, b');
  });

  it('stays a plain separated list at three names', () => {
    expect(formatNameList(['a', 'b', 'c'], 'zh')).toBe('a、b、c');
    expect(formatNameList(['a', 'b', 'c'], 'en')).toBe('a, b, c');
  });

  it('adds nothing around a single name', () => {
    expect(formatNameList(['only'], 'zh')).toBe('only');
    expect(formatNameList(['only'], 'en')).toBe('only');
  });
});

describe('cooldownEtaMinutes', () => {
  it('is 0 for a missing or already-elapsed retry_at', () => {
    expect(cooldownEtaMinutes(null)).toBe(0);
    expect(cooldownEtaMinutes(undefined)).toBe(0);
    expect(cooldownEtaMinutes(new Date(Date.now() - 60_000).toISOString())).toBe(0);
  });

  it('rounds the remaining wait to whole minutes', () => {
    expect(cooldownEtaMinutes(new Date(Date.now() + 5 * 60_000 + 1_000).toISOString())).toBe(5);
  });
});

describe('formatUsd', () => {
  // A value in dollars is a report, never a bill: two decimals, a sub-cent
  // figure never reads as free, and a negative one never appears.
  it('MH-USAGE-028: renders dollars with cents, a floor below one cent, and never a negative', () => {
    expect(formatUsd(1234.5, 'en-US')).toBe('$1,234.50');
    expect(formatUsd(1234.5, 'zh-CN')).toBe('$1,234.50');
    expect(formatUsd(0, 'en-US')).toBe('$0.00');
    expect(formatUsd(0.001, 'en-US')).toBe('<$0.01');
    expect(formatUsd(-3, 'en-US')).toBe('$0.00');
  });
});

describe('formatCost', () => {
  it('MH-USAGE-032: marks a floor 「≥」, a floor of zero included, and leaves an exact figure bare', () => {
    expect(formatCost(0, true, 'en-US')).toBe('≥ $0.00');
    expect(formatCost(0, false, 'en-US')).toBe('$0.00');
    expect(formatCost(12.5, true, 'en-US')).toBe('≥ $12.50');
    expect(formatCost(12.5, undefined, 'en-US')).toBe('$12.50');
    expect(atLeast('2.0×', true)).toBe('≥ 2.0×');
    expect(atLeast('2.0×', false)).toBe('2.0×');
  });
});

describe('formatSmallUsd', () => {
  it('MH-HOSTED-UI-003: keeps the first significant digits of a per-call price, and never shows a nonzero price as zero', () => {
    expect(formatSmallUsd(0.5)).toBe('0.50');
    expect(formatSmallUsd(0.005)).toBe('0.005');
    expect(formatSmallUsd(0.00005)).toBe('0.00005');
    // Below a hundredth of a cent: two significant digits, not 0.
    expect(formatSmallUsd(0.0000123)).toBe('0.000012');
    expect(formatSmallUsd(0.00000001)).toBe('0.00000001');
    expect(formatSmallUsd(0)).toBe('0');
  });
});
