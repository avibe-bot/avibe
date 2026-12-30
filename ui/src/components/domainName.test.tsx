// @vitest-environment jsdom
// The domain name's rules and the one sentence the field says for each (product, 2026-11-25).
import { cleanup, render, screen } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it } from 'vitest';

import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import { DomainField } from './DomainField';
import { domainNameProblem, validDomainName, type DomainNameProblem } from './domainName';

afterEach(cleanup);

describe('domainNameProblem', () => {
  it.each<[string, DomainNameProblem | null]>([
    ['max', null],
    ['a'.repeat(46), null],
    ['max-well', null],
    ['m4x', null],
    // One reason each.
    ['max well', 'characters'],
    ['max_1', 'characters'],
    ['max.app', 'characters'],
    ['小明', 'characters'],
    ['m', 'short'],
    ['ab', 'short'],
    ['a-b', 'short'],
    ['x-1', 'short'],
    ['1-2', 'short'],
    ['a'.repeat(47), 'long'],
    ['-max', 'hyphenEnds'],
    ['max-', 'hyphenEnds'],
    ['ab-', 'hyphenEnds'],
    ['ab--cd', 'doubleHyphen'],
    ['xn--max', 'doubleHyphen'],
  ])('%s → %s', (name, problem) => {
    expect(domainNameProblem(name)).toBe(problem);
    expect(validDomainName(name)).toBe(problem === null);
  });

  it('allows a held short name (ab, a-b) only when allowHeld is true, without relaxing other rules', () => {
    for (const held of ['ab', 'a-b']) {
      expect(domainNameProblem(held)).toBe('short');
      expect(validDomainName(held)).toBe(false);
      expect(domainNameProblem(held, true)).toBeNull();
      expect(validDomainName(held, true)).toBe(true);
    }
    expect(domainNameProblem('a', true)).toBe('short');
    expect(domainNameProblem('-a', true)).toBe('hyphenEnds');
    expect(domainNameProblem('ab--cd', true)).toBe('doubleHyphen');
  });

  it('says one reason at a time: characters, then length, then where the hyphens are', () => {
    // Characters come first, whatever else is wrong.
    expect(domainNameProblem('-_')).toBe('characters');
    expect(domainNameProblem(`-${'a'.repeat(46)}_`)).toBe('characters');
    // Then length: a lone hyphen is too short before it is a hyphen at the end.
    expect(domainNameProblem('-')).toBe('short');
    expect(domainNameProblem(`-${'a'.repeat(46)}`)).toBe('long');
    // Then the ends before the third and fourth places.
    expect(domainNameProblem('ab--')).toBe('hyphenEnds');
    expect(domainNameProblem('-b--cd')).toBe('hyphenEnds');
  });

  it('an empty name breaks no rule, and is not a name avibe.bot can take', () => {
    expect(domainNameProblem('')).toBeNull();
    expect(validDomainName('')).toBe(false);
  });
});

describe('DomainField', () => {
  const field = (lng: 'en' | 'zh', name: string) => {
    const i18n = createInstance();
    void i18n.init({ lng, resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
    return render(<I18nextProvider i18n={i18n}><DomainField name={name} check={name ? "invalid" : null} label="name" onChange={() => undefined} /></I18nextProvider>);
  };

  it.each<[string, keyof typeof en.domainField]>([
    ['max well', 'invalid'],
    ['m', 'short'],
    ['ab', 'short'],
    ['a-b', 'short'],
    ['a'.repeat(47), 'long'],
    ['max-', 'hyphenEnds'],
    ['ab--cd', 'doubleHyphen'],
  ])('says why %s cannot be had, in both languages', (name, key) => {
    field('en', name);
    expect(screen.getByRole('status').textContent).toBe(en.domainField[key]);
    cleanup();
    field('zh', name);
    expect(screen.getByRole('status').textContent).toBe(zh.domainField[key]);
  });

  it('pins the registered and minimum-3 strings byte for byte in both languages', () => {
    expect(en.domainField.taken).toBe('This name is already registered.');
    expect(zh.domainField.taken).toBe('这个名字已被注册。');
    expect(en.domainField.short).toBe('At least 3 characters');
    expect(zh.domainField.short).toBe('至少 3 个字符');
    expect(en.devices.claim.taken).toBe('This name is already registered.');
    expect(zh.devices.claim.taken).toBe('这个名字已被注册。');
    expect(en.devices.claim.problem.nameTaken).toBe(
      'This name is already registered. Nothing was bound. Turn it on again and choose another name.',
    );
    expect(zh.devices.claim.problem.nameTaken).toBe(
      '这个名字已被注册。什么都没有绑定。请再开启一次并换一个名字。',
    );
  });

  it.each<['en' | 'zh', string]>([
    ['en', 'Others can see this name, so do not use a phone number. 3 to 46 characters: lowercase letters, digits or hyphens.'],
    ['zh', '别人看得到这个名字，别用手机号。3 到 46 个字符，用小写字母、数字或连字符。'],
  ])('shows the new name rules before typing in %s without announcing an error', (lng, rules) => {
    field(lng, '');
    expect(screen.getByText(rules).hidden).toBe(false);
    expect(screen.getByRole('textbox', { description: rules })).toBeTruthy();
    expect(screen.getByRole('status').textContent).toBe('');
  });
});
