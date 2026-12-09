import { describe, expect, it } from 'vitest';

import {
  classifyEnvUpdateField,
  maskEnvValue,
  parseEnvContent,
  suggestSecretNameFromFilename,
} from './vaultEnvImport';

describe('parseEnvContent', () => {
  it('parses comments, export prefix, quotes, escapes, empty values, and normalized keys', () => {
    const sample = [
      '# project config',
      '',
      'DATABASE_URL=postgres://dev:demo_pass@localhost:5432/myapp # local db',
      'export OPENAI_API_KEY="sk-demo-0000000000009f3a"',
      "SINGLE_QUOTED='raw#not-a-comment'",
      'MULTILINE="line1\\nline2"',
      'next-public-api=pk_demo_0000000000008d2e',
      'DEBUG_TOKEN=',
    ].join('\n');

    const result = parseEnvContent(sample);
    expect(result.commentLines).toBe(1);
    expect(result.ignoredLines).toBe(0);
    expect(result.unterminatedQuoteLine).toBeNull();
    expect(result.entries.map((e) => [e.fieldName, e.value, e.isEmpty, e.normalizedFrom])).toEqual([
      ['database_url', 'postgres://dev:demo_pass@localhost:5432/myapp', false, undefined],
      ['openai_api_key', 'sk-demo-0000000000009f3a', false, undefined],
      ['single_quoted', 'raw#not-a-comment', false, undefined],
      ['multiline', 'line1\nline2', false, undefined],
      ['next_public_api', 'pk_demo_0000000000008d2e', false, 'next-public-api'],
      ['debug_token', '', true, undefined],
    ]);
    expect(result.entries[0].maskedValue).toBe('post••••yapp');
    expect(result.entries[5].maskedValue).toBe('');
  });

  it('deduplicates keys (last wins) and disambiguates normalized collisions', () => {
    const result = parseEnvContent('FOO=old\nFOO=new\nfoo-bar=1\nFOO_BAR=2\n123KEY=val');
    expect(result.entries.map((e) => [e.fieldName, e.value])).toEqual([
      ['foo', 'new'],
      ['foo_bar', '1'],
      ['foo_bar_2', '2'],
      ['f_123key', 'val'],
    ]);
  });
  it('preserves trailing spaces on the first line of multiline quoted values', () => {
    const result = parseEnvContent('DOUBLE="first  \nsecond"\nSINGLE=\'one  \ntwo\'');
    expect(result.entries.map((e) => [e.fieldName, e.value])).toEqual([
      ['double', 'first  \nsecond'],
      ['single', 'one  \ntwo'],
    ]);
  });

  it('reports unterminated quotes and ignored lines without crashing', () => {
    const result = parseEnvContent('not-a-key-value-line\nGOOD=value\nBROKEN="unclosed\nNEXT=1');
    expect(result.ignoredLines).toBe(1);
    expect(result.unterminatedQuoteLine).toBe(3);
  });
});

describe('maskEnvValue & suggestSecretNameFromFilename & classifyEnvUpdateField', () => {
  it('masks short and long values safely', () => {
    expect(maskEnvValue('')).toBe('');
    expect(maskEnvValue('abc')).toBe('••••••••');
    expect(maskEnvValue('abcdef')).toBe('••••••••');
    expect(maskEnvValue('12charsecret')).toBe('••••••••');
    expect(maskEnvValue('postgres://localhost/myapp')).toBe('post••••yapp');
  });

  it('derives valid uppercase Vault secret names from filenames', () => {
    expect(suggestSecretNameFromFilename('.env')).toBe('APP_ENV');
    expect(suggestSecretNameFromFilename('.env.local')).toBe('APP_ENV');
    expect(suggestSecretNameFromFilename('my-app.env')).toBe('MY_APP_ENV');
    expect(suggestSecretNameFromFilename('billing.env.production')).toBe('BILLING_ENV');
  });

  it('classifies add, overwrite, keep, and empty entries against existing fields', () => {
    const parsed = parseEnvContent('DATABASE_URL=pg\nNEW_KEY=123\nEMPTY=');
    const existing = new Set(['database_url']);
    expect(classifyEnvUpdateField(parsed.entries[0], existing, 'keep')).toBe('keep');
    expect(classifyEnvUpdateField(parsed.entries[0], existing, 'overwrite')).toBe('overwrite');
    expect(classifyEnvUpdateField(parsed.entries[1], existing, 'keep')).toBe('add');
    expect(classifyEnvUpdateField(parsed.entries[2], existing, 'overwrite')).toBe('empty');
  });
});
