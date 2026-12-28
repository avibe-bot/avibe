// Shared syntax parsing for the theme guard and structural tests.
// Uses TypeScript 7's standalone createSourceFile so callers get a parented
// AST in UTF-16 offsets without loading imports or disk files.
import { API, ScriptKind } from 'typescript/sync';
import { SyntaxKind, createScanner } from 'typescript/ast';
import { createToken } from 'typescript/ast/factory';

let api = null;

/** One file's syntax tree, parented, in UTF-16 offsets of `text`. */
export function parseSource(text, fileName) {
  // TypeScript owns the child process and kills it on Node exit.
  api ??= new API();
  const scriptKind = /(?:\.d)?\.[mc]?ts$/.test(fileName) ? ScriptKind.TS : ScriptKind.TSX;
  const retained = api.createSourceFile(fileName, text, { scriptKind });
  const { sourceFile } = retained;
  retained.dispose();
  return sourceFile;
}

const isTokenNode = (node) => node.kind <= SyntaxKind.LastToken;

/**
 * TS5 `node.getChildren(sourceFile)` without its `SyntaxList` wrappers: the AST children
 * in source order, plus the punctuation and keyword tokens the AST does not store,
 * recovered by scanning the gaps between children -- the same technique TS7's own
 * `getTokenAtPosition`/`findNextToken` use. Recovered tokens are real token nodes
 * (`getStart`, `getText`, `parent`).
 */
export function childrenOf(node, sourceFile) {
  if (isTokenNode(node)) return [];
  const nodes = [];
  node.forEachChild((child) => { nodes.push(child); }, (list) => { nodes.push(...list); });
  nodes.sort((a, b) => a.pos - b.pos);
  const out = [];
  const scanner = createScanner(true, sourceFile.languageVariant, sourceFile.text);
  const recover = (from, to) => {
    if (from >= to) return;
    // Stop at `to` exactly, as astnav does: the scanner knows nothing about the AST,
    // and past the gap it would read the next child's bytes (`# {…}` in JSX text
    // scans as a zero-width PrivateIdentifier forever).
    scanner.resetTokenState(from);
    for (let left = from; left < to;) {
      const kind = scanner.scan();
      const end = scanner.getTokenEnd();
      if (kind === SyntaxKind.EndOfFile || end > to || end <= left) break;
      const token = createToken(kind);
      token.pos = scanner.getTokenFullStart();
      token.end = end;
      token.parent = node;
      out.push(token);
      left = end;
    }
  };
  let cursor = node.pos;
  for (const child of nodes) {
    recover(cursor, child.pos);
    out.push(child);
    cursor = child.end;
  }
  recover(cursor, node.end);
  return out;
}
