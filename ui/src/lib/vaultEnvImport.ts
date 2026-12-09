// Pure browser-side `.env` parser and multi-field Vault import planner.
// Plaintext stays strictly in browser memory; masked previews avoid rendering raw values.
import { VAULT_FIELD_PATTERN } from './vaultFields';

export type ParsedEnvEntry = {
  id: string;
  /** Original variable key from the `.env` line (e.g. `DATABASE_URL` or `next-public-api`). */
  envKey: string;
  /** Validated lowercase Vault field name (`^[a-z][a-z0-9_]{0,63}$`). */
  fieldName: string;
  /** Set when `envKey` needed character/case normalization beyond simple lowercasing. */
  normalizedFrom?: string;
  /** Raw parsed value (held in memory only for browser-side sealing; never rendered in clear). */
  value: string;
  /** Masked preview safe to display in the review list (e.g. `post••••yapp`). */
  maskedValue: string;
  /** Empty-value entries (`DEBUG_TOKEN=`) default to unchecked and skipped. */
  isEmpty: boolean;
};

export type EnvParseResult = {
  entries: ParsedEnvEntry[];
  commentLines: number;
  ignoredLines: number;
};

export type EnvFieldDiffKind = 'add' | 'overwrite' | 'keep' | 'empty';

const MAX_FIELD_NAME_LEN = 64;

/** Produce a compact masked preview without exposing sensitive middle characters. */
export function maskEnvValue(value: string): string {
  if (!value) return '';
  if (value.length >= 12) {
    return `${value.slice(0, 4)}••••${value.slice(-4)}`;
  }
  if (value.length >= 6) {
    return `${value.slice(0, 2)}••${value.slice(-2)}`;
  }
  return '••••';
}

/** Normalize an arbitrary `.env` key into a valid Vault field name (`^[a-z][a-z0-9_]{0,63}$`). */
export function normalizeEnvKeyToFieldName(rawKey: string, used: ReadonlySet<string>): {
  fieldName: string;
  normalizedFrom?: string;
} {
  const trimmed = rawKey.trim();
  const lowered = trimmed.toLowerCase();
  let candidate = lowered
    .replace(/[^a-z0-9_]+/g, '_')
    .replace(/^_+/, '')
    .replace(/_+$/, '');
  if (!candidate || !/^[a-z]/.test(candidate)) {
    candidate = `f_${candidate || 'var'}`;
  }
  candidate = candidate.slice(0, MAX_FIELD_NAME_LEN);
  let unique = candidate;
  let suffix = 2;
  while (used.has(unique) || !VAULT_FIELD_PATTERN.test(unique)) {
    const tail = `_${suffix++}`;
    unique = `${candidate.slice(0, MAX_FIELD_NAME_LEN - tail.length)}${tail}`;
  }
  const exactUppercaseMatch = trimmed === unique.toUpperCase();
  return {
    fieldName: unique,
    normalizedFrom: exactUppercaseMatch ? undefined : trimmed,
  };
}

function unescapeDoubleQuoted(raw: string): string {
  let out = '';
  for (let i = 0; i < raw.length; i += 1) {
    const ch = raw[i];
    if (ch === '\\' && i + 1 < raw.length) {
      const next = raw[i + 1];
      if (next === 'n') { out += '\n'; i += 1; continue; }
      if (next === 'r') { out += '\r'; i += 1; continue; }
      if (next === 't') { out += '\t'; i += 1; continue; }
      if (next === '"' || next === '\\' || next === '$') { out += next; i += 1; continue; }
    }
    out += ch;
  }
  return out;
}

function stripUnquotedInlineComment(raw: string): string {
  // Standard dotenv rule: an unquoted `#` preceded by whitespace starts an inline comment.
  for (let i = 0; i < raw.length; i += 1) {
    if (raw[i] === '#' && (i === 0 || /\s/.test(raw[i - 1]))) {
      return raw.slice(0, i).trim();
    }
  }
  return raw.trim();
}

/**
 * Parse `.env` text cleanly in the browser:
 * - ignores blank lines and `#` comment lines (counting comments for feedback)
 * - supports optional `export ` prefix, single/double quotes (including multiline double-quoted values)
 * - last duplicate key wins (matching dotenv runtime semantics)
 */
export function parseEnvContent(text: string): EnvParseResult {
  const lines = text.replace(/\r\n/g, '\n').replace(/\r/g, '\n').split('\n');
  let commentLines = 0;
  let ignoredLines = 0;
  const rawOrder: string[] = [];
  const rawByKey = new Map<string, { envKey: string; value: string }>();

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }
    if (trimmed.startsWith('#')) {
      commentLines += 1;
      i += 1;
      continue;
    }
    const withoutExport = trimmed.startsWith('export ') && trimmed.slice(7).includes('=')
      ? trimmed.slice(7).trimStart()
      : trimmed;
    const eqIndex = withoutExport.indexOf('=');
    if (eqIndex <= 0) {
      ignoredLines += 1;
      i += 1;
      continue;
    }
    const envKey = withoutExport.slice(0, eqIndex).trim();
    if (!envKey || /\s/.test(envKey)) {
      ignoredLines += 1;
      i += 1;
      continue;
    }
    const rest = withoutExport.slice(eqIndex + 1).trimStart();
    let value: string;
    if (rest.startsWith('"')) {
      // Double-quoted value (supports escapes and multiline values).
      let acc = rest.slice(1);
      let closed = false;
      const findUnescapedQuote = (s: string) => {
        for (let j = 0; j < s.length; j += 1) {
          if (s[j] === '\\') { j += 1; continue; }
          if (s[j] === '"') return j;
        }
        return -1;
      };
      let closingIndex = findUnescapedQuote(acc);
      while (closingIndex === -1 && i + 1 < lines.length) {
        i += 1;
        acc += `\n${lines[i]}`;
        closingIndex = findUnescapedQuote(acc);
      }
      if (closingIndex >= 0) {
        closed = true;
        value = unescapeDoubleQuoted(acc.slice(0, closingIndex));
      } else {
        value = unescapeDoubleQuoted(acc);
      }
      void closed;
    } else if (rest.startsWith("'")) {
      // Single-quoted literal value (supports multiline).
      let acc = rest.slice(1);
      let closingIndex = acc.indexOf("'");
      while (closingIndex === -1 && i + 1 < lines.length) {
        i += 1;
        acc += `\n${lines[i]}`;
        closingIndex = acc.indexOf("'");
      }
      value = closingIndex >= 0 ? acc.slice(0, closingIndex) : acc;
    } else {
      value = stripUnquotedInlineComment(rest);
    }

    if (!rawByKey.has(envKey)) rawOrder.push(envKey);
    rawByKey.set(envKey, { envKey, value });
    i += 1;
  }

  const usedFields = new Set<string>();
  const entries: ParsedEnvEntry[] = rawOrder.map((key, idx) => {
    const item = rawByKey.get(key)!;
    const { fieldName, normalizedFrom } = normalizeEnvKeyToFieldName(item.envKey, usedFields);
    usedFields.add(fieldName);
    const isEmpty = item.value.length === 0;
    return {
      id: `${idx}:${fieldName}`,
      envKey: item.envKey,
      fieldName,
      normalizedFrom,
      value: item.value,
      maskedValue: maskEnvValue(item.value),
      isEmpty,
    };
  });

  return { entries, commentLines, ignoredLines };
}

/** Suggest a valid Vault secret name from an uploaded `.env` filename. */
export function suggestSecretNameFromFilename(filename?: string | null): string {
  const base = (filename ?? '').trim().split(/[\\/]/).pop() ?? '';
  if (!base || /^\.env(\.[^.]+)?$/i.test(base)) {
    return 'APP_ENV';
  }
  const stem = base
    .replace(/\.env(\.[^.]+)?$/i, '')
    .replace(/[^A-Za-z0-9_]+/g, '_')
    .replace(/^_+|_+$/g, '')
    .toUpperCase();
  if (!stem) return 'APP_ENV';
  const prefixed = /^[A-Z_]/.test(stem) ? stem : `APP_${stem}`;
  return prefixed.endsWith('_ENV') ? prefixed : `${prefixed}_ENV`;
}

/** Classify each parsed field against an existing secret's field list for incremental updates. */
export function classifyEnvUpdateField(
  entry: ParsedEnvEntry,
  existingFields: ReadonlySet<string>,
  conflictPolicy: 'keep' | 'overwrite',
): EnvFieldDiffKind {
  if (entry.isEmpty) return 'empty';
  if (!existingFields.has(entry.fieldName)) return 'add';
  return conflictPolicy === 'overwrite' ? 'overwrite' : 'keep';
}
