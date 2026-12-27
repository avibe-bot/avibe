import { describe, expect, it } from 'vitest';
import i18next from 'i18next';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { formatRowSummary } from './conversationRowSummary';

describe('formatRowSummary through the real i18n catalogs', () => {
  it('interpolates {{name}} in English and Chinese image summaries and handles unnamed images', async () => {
    const instance = i18next.createInstance();
    await instance.init({
      lng: 'en',
      resources: {
        en: { translation: en },
        zh: { translation: zh },
      },
      interpolation: { escapeValue: false },
    });

    const tEn = instance.getFixedT('en');
    const tZh = instance.getFixedT('zh');

    expect(formatRowSummary({ kind: 'image', text: 'Onboarding, step two' }, tEn)).toBe(
      'Image: Onboarding, step two',
    );
    expect(formatRowSummary({ kind: 'image', text: '' }, tEn)).toBe('Image');

    expect(formatRowSummary({ kind: 'image', text: '新手引导第二步' }, tZh)).toBe(
      '图片：新手引导第二步',
    );
    expect(formatRowSummary({ kind: 'image', text: '' }, tZh)).toBe('图片');

    expect(formatRowSummary({ text: 'CI is green.' }, tEn)).toBe('CI is green.');
    expect(formatRowSummary(null, tEn)).toBeNull();
    expect(formatRowSummary(undefined, tEn)).toBeNull();
  });
});
