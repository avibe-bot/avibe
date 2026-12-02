import { describe, expect, it } from 'vitest';

import {
  fontWeightSamplesForLang,
  validateFontWeightMeasurements,
} from './design-shot-fonts.mjs';

describe('design-shot font weight verification', () => {
  it('checks Latin for en and both Latin and CJK for zh', () => {
    expect(fontWeightSamplesForLang('en').map((s) => s.label)).toEqual(['Latin']);
    expect(fontWeightSamplesForLang('zh').map((s) => s.label)).toEqual(['Latin', 'CJK']);
  });

  it('passes when document.fonts.check succeeds and heading weights render heavier than regular', () => {
    expect(() => validateFontWeightMeasurements([
      {
        label: 'Latin',
        fontFamily: 'Inter, sans-serif',
        checks: { 400: true, 600: true, 700: true },
        ink: { 400: 10000, 600: 12500, 700: 14000 },
      },
      {
        label: 'CJK',
        fontFamily: 'Inter, sans-serif',
        checks: { 400: true, 600: true, 700: true },
        ink: { 400: 20000, 600: 26000, 700: 28000 },
      },
    ])).not.toThrow();
  });

  it('fails when semibold or bold collapses to regular ink (broken minimal container)', () => {
    expect(() => validateFontWeightMeasurements([
      {
        label: 'CJK',
        fontFamily: 'Inter, sans-serif',
        checks: { 400: true, 600: true, 700: true },
        ink: { 400: 20000, 600: 20000, 700: 20000 },
      },
    ])).toThrow(/weight 600 collapsed toward regular 400[\s\S]*weight 700 collapsed toward regular 400/);
  });

  it('fails when document.fonts.check reports a missing weight or glyphs are empty', () => {
    expect(() => validateFontWeightMeasurements([
      {
        label: 'Latin',
        fontFamily: 'Inter, sans-serif',
        checks: { 400: true, 600: false, 700: true },
        ink: { 400: 10000, 600: 12000, 700: 14000 },
      },
    ])).toThrow(/document\.fonts\.check failed for weight 600/);

    expect(() => validateFontWeightMeasurements([
      {
        label: 'Latin',
        fontFamily: 'Inter, sans-serif',
        checks: { 400: true, 600: true, 700: true },
        ink: { 400: 0, 600: 0, 700: 0 },
      },
    ])).toThrow(/rendered no visible glyphs/);
  });
});
