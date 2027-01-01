/** @vitest-environment node */

import { readdirSync, readFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseSync } from 'oxc-parser';
import { describe, expect, it } from 'vitest';

/**
 * Keeps the write-hold boundary shut (`direct` version 4).
 *
 * Every place in `ui/src` (outside tests) that can send without going through
 * the page's wrapped `window.fetch` must either wait behind the write hold or
 * be listed below with its one-line reason. Adding a new WebSocket, beacon,
 * XHR, EventSource, form submit, non-wrapper fetch, or service worker
 * registration turns this test red until it is placed behind the hold or
 * audited here.
 */

type InventoryKind =
  | 'new WebSocket'
  | 'sendBeacon'
  | 'XMLHttpRequest'
  | 'new EventSource'
  | 'form.submit'
  | 'non-window fetch call'
  | 'saved/indirect fetch'
  | 'serviceWorker.register';

type InventoryKey = `${string}::${InventoryKind}`;

type AllowedSite = {
  count: number;
  reason: string;
};

const ALLOWED_SITES: Record<InventoryKey, AllowedSite> = {
  'components/workbench/TerminalView.tsx::new WebSocket': {
    count: 1,
    reason: 'Tracked by trackPageSocket (omits writes: held while open) and awaits pageSocketsUnblocked() before opening.',
  },
  'lib/workbenchEventSource.ts::new WebSocket': {
    count: 1,
    reason: 'Same-origin event stream; only sends "ping" liveness frames, never writes.',
  },
  'lib/workbenchEventSource.ts::new EventSource': {
    count: 1,
    reason: 'Same-origin SSE fallback; read-only HTTP GET.',
  },
  'lib/avibeFetch.ts::new WebSocket': {
    count: 1,
    reason: 'Connects to avibe.bot cloud voice endpoint, not the instance origin.',
  },
  'components/devices/claimFlow.ts::form.submit': {
    count: 1,
    reason: 'Top-level form navigation to avibe.bot for device claim, not the instance origin.',
  },
  'components/onboarding/providers/gatewayBootstrap.ts::non-window fetch call': {
    count: 2,
    reason: 'Injected deps.fetch parameter; production callers pass apiFetch (which calls window.fetch).',
  },
  'lib/pageConnections.ts::saved/indirect fetch': {
    count: 2,
    reason: 'The fetch wrapper itself: binds and replaces window.fetch inside installPageFetchCounting().',
  },
  'lib/webPush.ts::serviceWorker.register': {
    count: 1,
    reason: 'Registers /push-sw.js (which POSTs /api/web-push/subscriptions on pushsubscriptionchange) only when hasNativeCapability("push") is false; pageCanHoldWrites() also requires no active serviceWorker.controller.',
  },
  'lib/webPushBindingRepair.ts::serviceWorker.register': {
    count: 1,
    reason: 'Registers /push-sw.js for loopback browser push repair only; never runs in the remote native shell, and pageCanHoldWrites() requires no active serviceWorker.controller.',
  },
};

const SRC_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const SOURCE_EXTENSIONS = new Set(['.ts', '.tsx', '.js', '.jsx', '.mjs', '.cjs']);
const IGNORED_DIRS = new Set(['__tests__', '__fixtures__', 'node_modules']);

function collectSourceFiles(dir: string, out: string[] = []): string[] {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const full = resolve(dir, entry.name);
    if (entry.isDirectory()) {
      if (!IGNORED_DIRS.has(entry.name)) collectSourceFiles(full, out);
      continue;
    }
    if (!entry.isFile()) continue;
    if (
      entry.name.endsWith('.d.ts')
      || /\.test\.[cm]?[jt]sx?$/.test(entry.name)
      || /\.spec\.[cm]?[jt]sx?$/.test(entry.name)
    ) {
      continue;
    }
    const dot = entry.name.lastIndexOf('.');
    if (dot !== -1 && SOURCE_EXTENSIONS.has(entry.name.slice(dot))) {
      out.push(full);
    }
  }
  return out;
}

type AstNode = Record<string, unknown> & { type: string };

const WINDOW_GLOBALS = new Set(['window', 'globalThis', 'self']);
const OTHER_REALM_OBJECTS = new Set(['contentWindow', 'parent', 'top', 'opener', 'frames']);

function isNode(value: unknown): value is AstNode {
  return typeof value === 'object' && value !== null && typeof (value as { type?: unknown }).type === 'string';
}

function unwrapChain(node: AstNode): AstNode {
  return node.type === 'ChainExpression' && isNode(node.expression) ? node.expression : node;
}

function memberPropertyName(node: AstNode): string | null {
  if (node.type !== 'MemberExpression') return null;
  if (!node.computed && isNode(node.property) && node.property.type === 'Identifier') {
    return String(node.property.name);
  }
  if (node.computed && isNode(node.property) && node.property.type === 'Literal' && typeof node.property.value === 'string') {
    return node.property.value;
  }
  return null;
}

function isWindowGlobalExpr(node: AstNode): boolean {
  return node.type === 'Identifier' && WINDOW_GLOBALS.has(String(node.name));
}

function isOtherRealmExpr(node: AstNode): boolean {
  if (node.type === 'Identifier' && OTHER_REALM_OBJECTS.has(String(node.name))) return true;
  if (node.type === 'MemberExpression') {
    const prop = memberPropertyName(node);
    if (prop !== null && OTHER_REALM_OBJECTS.has(prop)) return true;
  }
  return false;
}

function isTypeNode(type: string): boolean {
  return type.startsWith('TS') && type !== 'TSAsExpression' && type !== 'TSSatisfiesExpression' && type !== 'TSNonNullExpression';
}

function collectPatternNames(pattern: unknown, out: Set<string>): void {
  if (!isNode(pattern)) return;
  switch (pattern.type) {
    case 'Identifier':
      out.add(String(pattern.name));
      return;
    case 'AssignmentPattern':
      collectPatternNames(pattern.left, out);
      return;
    case 'RestElement':
      collectPatternNames(pattern.argument, out);
      return;
    case 'ArrayPattern':
      if (Array.isArray(pattern.elements)) {
        for (const el of pattern.elements) collectPatternNames(el, out);
      }
      return;
    case 'ObjectPattern':
      if (Array.isArray(pattern.properties)) {
        for (const prop of pattern.properties) {
          if (!isNode(prop)) continue;
          if (prop.type === 'RestElement') collectPatternNames(prop.argument, out);
          else collectPatternNames(prop.value, out);
        }
      }
      return;
  }
}

// Fast pre-filter: a file without any of these tokens cannot contain a matching
// AST construct (word boundaries also match string literals like `['fetch']`).
const CANDIDATE_RE =
  /\b(?:WebSocket|EventSource|XMLHttpRequest|sendBeacon|submit|requestSubmit|fetch|serviceWorker)\b/;

function scanFile(filePath: string): Map<InventoryKind, number> {
  const source = readFileSync(filePath, 'utf8');
  if (!CANDIDATE_RE.test(source)) return new Map();
  const parsed = parseSync(filePath, source);
  if (parsed.errors.length > 0) {
    throw new Error(`Failed to parse ${filePath}: ${parsed.errors[0].message}`);
  }

  const hits = new Map<InventoryKind, number>();
  const record = (kind: InventoryKind) => {
    hits.set(kind, (hits.get(kind) ?? 0) + 1);
  };

  const visit = (
    node: unknown,
    parent: AstNode | null,
    parentKey: string | null,
    shadowedFetch: boolean,
  ): void => {
    if (Array.isArray(node)) {
      for (const item of node) visit(item, parent, parentKey, shadowedFetch);
      return;
    }
    if (!isNode(node)) return;
    if (isTypeNode(node.type)) return;

    let nextShadowed = shadowedFetch;
    if (
      node.type === 'FunctionDeclaration'
      || node.type === 'FunctionExpression'
      || node.type === 'ArrowFunctionExpression'
    ) {
      const paramNames = new Set<string>();
      if (Array.isArray(node.params)) {
        for (const param of node.params) collectPatternNames(param, paramNames);
      }
      if (paramNames.has('fetch')) nextShadowed = true;
    }

    // 1. `new WebSocket(...)` and `new EventSource(...)` (direct or via window/globalThis/self)
    if (node.type === 'NewExpression' && isNode(node.callee)) {
      const callee = unwrapChain(node.callee);
      const name = callee.type === 'Identifier'
        ? String(callee.name)
        : callee.type === 'MemberExpression'
          ? memberPropertyName(callee)
          : null;
      if (name === 'WebSocket') record('new WebSocket');
      if (name === 'EventSource') record('new EventSource');
      if (name === 'XMLHttpRequest') record('XMLHttpRequest');
    }

    // 2. `XMLHttpRequest` referenced as any runtime value
    if (
      node.type === 'Identifier'
      && node.name === 'XMLHttpRequest'
      && !(parent?.type === 'MemberExpression' && parentKey === 'property' && !parent.computed)
      && !(parent?.type === 'Property' && parentKey === 'key' && !parent.computed)
    ) {
      record('XMLHttpRequest');
    }
    if (node.type === 'MemberExpression' && memberPropertyName(node) === 'XMLHttpRequest') {
      record('XMLHttpRequest');
    }

    // 3. `sendBeacon` (navigator.sendBeacon or any member/identifier reference)
    if (node.type === 'MemberExpression' && memberPropertyName(node) === 'sendBeacon') {
      record('sendBeacon');
    }
    if (
      node.type === 'Identifier'
      && node.name === 'sendBeacon'
      && !(parent?.type === 'MemberExpression' && parentKey === 'property' && !parent.computed)
      && !(parent?.type === 'Property' && parentKey === 'key' && !parent.computed)
    ) {
      record('sendBeacon');
    }

    // 4. Call expressions: form submit, non-window fetch(), serviceWorker.register()
    if (node.type === 'CallExpression' && isNode(node.callee)) {
      const callee = unwrapChain(node.callee);
      if (callee.type === 'MemberExpression' && isNode(callee.object)) {
        const prop = memberPropertyName(callee);
        if (prop === 'submit' || prop === 'requestSubmit') {
          record('form.submit');
        }
        if (prop === 'fetch' && !isWindowGlobalExpr(callee.object)) {
          record('non-window fetch call');
        }
        if (prop === 'register') {
          const obj = unwrapChain(callee.object);
          if (
            (obj.type === 'Identifier' && obj.name === 'serviceWorker')
            || (obj.type === 'MemberExpression' && memberPropertyName(obj) === 'serviceWorker')
          ) {
            record('serviceWorker.register');
          }
        }
      }
    }

    // 5. Saved/indirect references to `fetch` (could bypass the wrapper if captured before install
    //    or taken from another realm). Direct calls `fetch(...)` and `window.fetch(...)` and
    //    `typeof ...` checks are allowed.
    if (
      (node.type === 'VariableDeclarator' && isNode(node.id) && node.id.type === 'ObjectPattern' && isNode(node.init))
      || (node.type === 'AssignmentExpression' && isNode(node.left) && node.left.type === 'ObjectPattern' && isNode(node.right))
    ) {
      const pattern = (node.type === 'VariableDeclarator' ? node.id : node.left) as AstNode;
      const sourceExpr = unwrapChain((node.type === 'VariableDeclarator' ? node.init : node.right) as AstNode);
      const fromWindowOrRealm = isWindowGlobalExpr(sourceExpr) || isOtherRealmExpr(sourceExpr);
      const fromNavigator = sourceExpr.type === 'Identifier' && sourceExpr.name === 'navigator';
      if (Array.isArray(pattern.properties)) {
        for (const prop of pattern.properties) {
          if (!isNode(prop) || prop.type !== 'Property' || !isNode(prop.key)) continue;
          const keyName = !prop.computed && prop.key.type === 'Identifier'
            ? String(prop.key.name)
            : prop.computed && prop.key.type === 'Literal' && typeof prop.key.value === 'string'
              ? prop.key.value
              : null;
          if (keyName === 'fetch' && fromWindowOrRealm) record('saved/indirect fetch');
          if (keyName === 'sendBeacon' && (fromNavigator || fromWindowOrRealm)) record('sendBeacon');
          if (keyName === 'XMLHttpRequest' && fromWindowOrRealm) record('XMLHttpRequest');
        }
      }
    }
    if (node.type === 'MemberExpression' && isNode(node.object) && memberPropertyName(node) === 'fetch') {
      const isDirectCall = parent?.type === 'CallExpression' && parentKey === 'callee';
      const isTypeof = parent?.type === 'UnaryExpression' && parent.operator === 'typeof';
      if (isOtherRealmExpr(node.object)) {
        record('saved/indirect fetch');
      } else if (isWindowGlobalExpr(node.object) && !isDirectCall && !isTypeof) {
        record('saved/indirect fetch');
      }
    }
    if (node.type === 'Identifier' && node.name === 'fetch' && !nextShadowed) {
      const isDirectCall = parent?.type === 'CallExpression' && parentKey === 'callee';
      const isTypeof = parent?.type === 'UnaryExpression' && parent.operator === 'typeof';
      const isNonValuePosition =
        (parent?.type === 'MemberExpression' && parentKey === 'property' && !parent.computed)
        || (parent?.type === 'Property' && parentKey === 'key' && !parent.computed && !parent.shorthand)
        || (parent?.type === 'MethodDefinition' && parentKey === 'key' && !parent.computed)
        || (parent?.type === 'PropertyDefinition' && parentKey === 'key' && !parent.computed)
        || (parent?.type === 'VariableDeclarator' && parentKey === 'id')
        || (parent?.type === 'FunctionDeclaration' && parentKey === 'id')
        || (parent?.type === 'FunctionExpression' && parentKey === 'id')
        || (parent?.type === 'ImportSpecifier' || parent?.type === 'ImportDefaultSpecifier')
        || (parent?.type === 'ExportSpecifier')
        || (parent?.type === 'LabeledStatement' && parentKey === 'label');
      if (!isDirectCall && !isTypeof && !isNonValuePosition) {
        record('saved/indirect fetch');
      }
    }

    for (const [key, value] of Object.entries(node)) {
      if (key === 'type' || key === 'start' || key === 'end' || key === 'span') continue;
      visit(value, node, key, nextShadowed);
    }
  };

  visit(parsed.program, null, null, false);
  return hits;
}

describe('page write-hold send-channel inventory', () => {
  it('accounts for every send path in ui/src that can bypass window.fetch', () => {
    const found: Record<string, number> = {};
    for (const file of collectSourceFiles(SRC_ROOT)) {
      const rel = relative(SRC_ROOT, file).replace(/\\/g, '/');
      for (const [kind, count] of scanFile(file)) {
        found[`${rel}::${kind}`] = count;
      }
    }

    const expected: Record<string, number> = {};
    for (const [key, entry] of Object.entries(ALLOWED_SITES)) {
      expected[key] = entry.count;
    }

    expect(
      found,
      'Every send path (and exact count per file/kind) must match ALLOWED_SITES — place new sites behind the write hold or document them here.',
    ).toEqual(expected);
  }, 15_000);

  it('keeps TerminalView WebSocket gated on pageSocketsUnblocked and tracked by trackPageSocket', () => {
    const terminalSource = readFileSync(resolve(SRC_ROOT, 'components/workbench/TerminalView.tsx'), 'utf8');
    expect(terminalSource).toContain('pageSocketsUnblocked');
    expect(terminalSource).toContain('trackPageSocket');
  });
});
