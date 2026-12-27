import { describe, expect, it } from 'vitest';
import i18next from 'i18next';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { formatRowSummary, sameRowSummary } from './conversationRowSummary';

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

    // The reader's own words, somebody else's by name, and the Agent's alone.
    const you = { kind: 'you' } as const;
    expect(formatRowSummary({ text: '都改', speaker: you }, tZh)).toBe('你：都改');
    expect(formatRowSummary({ text: 'Ship it', speaker: you }, tEn)).toBe('You: Ship it');
    expect(formatRowSummary({ text: '好', speaker: { kind: 'person', name: 'ann & co' } }, tZh)).toBe('ann & co：好');
    expect(formatRowSummary({ text: '？', speaker: you }, tZh)).toBe('你：？');
    // A long name leaves room for the words, and a blank one no bare colon.
    expect(formatRowSummary({ text: 'ok', speaker: { kind: 'person', name: 'alexandra.christopher.vanderbilt' } }, tEn)).toBe('alexandra.chris…: ok');
    expect(formatRowSummary({ text: 'ok', speaker: { kind: 'person', name: ' ' } }, tEn)).toBe('ok');
    // Messages without words.
    expect(formatRowSummary({ kind: 'image', text: '', speaker: you }, tZh)).toBe('你：图片');
    expect(formatRowSummary({ kind: 'annotation', text: '', speaker: you }, tZh)).toBe('你：批注');
    expect(formatRowSummary({ kind: 'annotation', text: '' }, tEn)).toBe('Annotation');
    expect(formatRowSummary({ text: '', speaker: you }, tZh)).toBeNull();
  });

  it('tells two rows apart by who spoke, not only by the words', () => {
    const said = { text: '好' };
    expect(sameRowSummary(said, { ...said })).toBe(true);
    expect(sameRowSummary(said, { ...said, speaker: { kind: 'you' } })).toBe(false);
    expect(sameRowSummary({ ...said, speaker: { kind: 'person', name: 'ann' } }, { ...said, speaker: { kind: 'person', name: 'bob' } })).toBe(false);
    expect(sameRowSummary({ ...said, speaker: { kind: 'you' } }, { ...said, speaker: { kind: 'you' } })).toBe(true);
  });
});
