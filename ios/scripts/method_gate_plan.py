"""Plan disjoint iOS XCTest assignments from compiled methods, never source counts."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
import hashlib
from pathlib import Path
import re

from scripts import ci_native_pr_tests as native

DATA = Path(__file__).resolve().parents[1] / 'ci'
REPO_ROOT = Path(__file__).resolve().parents[2]
TARGETS = tuple(native.SCHEMES)
IDENTIFIER = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
SHARDS = {'rc': 4, 'rc-drill': 4, 'optional-pr': 4}
PLANNER_VERSION = 2
SUPPORTED_PLANNER_VERSIONS = frozenset({1, 2})
UNREVIEWED_DEFAULT_TENTHS = 10
SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS = 600
RC_BUCKETS = frozenset({'MAIN_PATH', 'BOUNDARY_CONFIRMED', 'BOUNDARY_PRESUMED'})
RC_EXCLUDED_BUCKETS = frozenset({'RETAIN_NOT_AUTOMATIC', 'REMAINING_NIGHTLY_ONLY'})
ALL_RC_BUCKETS = RC_BUCKETS | RC_EXCLUDED_BUCKETS
MODE_EVENTS = {
    'rc': frozenset({'workflow_dispatch', 'push'}),
    'rc-drill': frozenset({'workflow_dispatch'}),
    'optional-pr': frozenset({'workflow_dispatch'}),
}
DORMANT_FILE = 'dormant-feature-rc.tsv'


@dataclass(frozen=True)
class DormantFlagEntry:
    feature_flag: str
    method: str
    swift_file: str
    container: str


def check_method(method):
    parts = method.split('/')
    if (len(parts) != 3 or parts[0] not in TARGETS or not all(IDENTIFIER.fullmatch(p) for p in parts[1:])
            or not parts[2].startswith('test')):
        raise ValueError(f'Invalid XCTest identity: {method!r}')
    return method


def rows(path, header):
    with path.open(encoding='utf-8', newline='') as stream:
        reader = csv.reader(stream, delimiter='\t', strict=True)
        if next(reader, None) != header.split():
            raise ValueError(f'Wrong TSV header: {path}')
        yield from reader


_SWIFT_DECL_MODIFIERS = frozenset({
    'public', 'internal', 'package', 'open', 'final', 'private', 'fileprivate',
    'nonisolated', 'override', 'static', 'mutating', 'nonmutating', 'indirect',
    'convenience', 'required', 'weak', 'unowned', 'lazy', 'dynamic', 'optional',
})
_SWIFT_ACCESS_MODIFIERS = frozenset({'public', 'internal', 'package', 'open', 'private', 'fileprivate'})
_SWIFT_DIRECTIVE_WORDS = frozenset({'if', 'elseif', 'else', 'endif', 'warning', 'error', 'sourceLocation'})


def _consume_swift_interpolation(source: str, start: int, *, mask_strings: bool, out: list[str]) -> int:
    """Consume a balanced ``(...)`` Swift string interpolation starting at ``start`` (the ``(``)."""
    n = len(source)
    i = start
    paren_depth = 0
    block_depth = 0
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ''
        if block_depth > 0:
            if ch == '/' and nxt == '*':
                block_depth += 1
                out.extend('  ' if mask_strings else '/*')
                i += 2
            elif ch == '*' and nxt == '/':
                block_depth -= 1
                out.extend('  ' if mask_strings else '*/')
                i += 2
            else:
                out.append('\n' if ch == '\n' else (' ' if mask_strings else ch))
                i += 1
            continue
        if ch == '/' and nxt == '/':
            while i < n and source[i] != '\n':
                out.append(' ' if mask_strings else source[i])
                i += 1
            continue
        if ch == '/' and nxt == '*':
            block_depth = 1
            out.extend('  ' if mask_strings else '/*')
            i += 2
            continue
        hashes = 0
        j = i
        while j < n and source[j] == '#':
            hashes += 1
            j += 1
        if j < n and source[j] == '"':
            i = _consume_swift_string(source, i, mask_strings=mask_strings, out=out, mask_delims=mask_strings)
            continue
        if ch == '(':
            paren_depth += 1
        elif ch == ')':
            paren_depth -= 1
        out.append('\n' if ch == '\n' else (' ' if mask_strings else ch))
        i += 1
        if paren_depth == 0:
            return i
    raise ValueError('Unterminated Swift string interpolation')


def _consume_swift_string(
    source: str,
    start: int,
    *,
    mask_strings: bool,
    out: list[str],
    mask_delims: bool = False,
) -> int:
    """Consume a Swift string literal (regular, multiline, raw) starting at ``start``."""
    n = len(source)
    hashes = 0
    j = start
    while j < n and source[j] == '#':
        hashes += 1
        j += 1
    triple = source[j:j + 3] == '"""'
    delim = '"""' if triple else '"'
    close_seq = delim + ('#' * hashes)
    start_end = j + len(delim)
    if mask_delims:
        out.extend(' ' * (start_end - start))
    else:
        out.append(source[start:start_end])
    k = start_end
    hash_seq = '#' * hashes
    while k < n:
        if source[k] == '\\' and (hashes == 0 or source[k + 1:k + 1 + hashes] == hash_seq):
            after_esc = k + 1 + hashes
            if after_esc < n and source[after_esc] == '(':
                if mask_strings:
                    out.extend(' ' * (after_esc - k))
                else:
                    out.append(source[k:after_esc])
                k = _consume_swift_interpolation(source, after_esc, mask_strings=mask_strings, out=out)
                continue
            esc_end = min(n, after_esc + 1)
            if mask_strings:
                out.extend('\n' if c == '\n' else ' ' for c in source[k:esc_end])
            else:
                out.append(source[k:esc_end])
            k = esc_end
            continue
        if source.startswith(close_seq, k):
            if mask_delims:
                out.extend(' ' * len(close_seq))
            else:
                out.append(close_seq)
            return k + len(close_seq)
        c = source[k]
        out.append(c if (not mask_strings or c == '\n') else ' ')
        k += 1
    raise ValueError('Unterminated Swift string literal')


def _strip_swift_comments(source: str, *, mask_strings: bool = False) -> str:
    """Remove Swift // and nested /* ... */ comments, optionally masking string literal interiors."""
    out: list[str] = []
    i, n = 0, len(source)
    block_depth = 0
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ''
        if block_depth > 0:
            if ch == '/' and nxt == '*':
                block_depth += 1
                i += 2
            elif ch == '*' and nxt == '/':
                block_depth -= 1
                i += 2
            else:
                if ch == '\n':
                    out.append('\n')
                i += 1
            continue
        if ch == '/' and nxt == '/':
            i += 2
            while i < n and source[i] != '\n':
                i += 1
            continue
        if ch == '/' and nxt == '*':
            block_depth = 1
            i += 2
            continue
        # Detect Swift raw/multiline/regular string literals (#*"..."#*, #*"""..."""#*).
        j = i
        while j < n and source[j] == '#':
            j += 1
        if j < n and source[j] == '"':
            i = _consume_swift_string(source, i, mask_strings=mask_strings, out=out)
            continue
        out.append(ch)
        i += 1
    if block_depth != 0:
        raise ValueError('Unterminated Swift block comment')
    return ''.join(out)


def _skip_ws(text: str, pos: int) -> int:
    n = len(text)
    while pos < n and text[pos].isspace():
        pos += 1
    return pos


def _skip_balanced(text: str, pos: int, open_ch: str, close_ch: str, *, context: str = 'Swift source') -> int:
    if pos >= len(text) or text[pos] != open_ch:
        raise ValueError(f'Expected {open_ch!r} in {context}')
    depth = 1
    i = pos + 1
    n = len(text)
    while i < n and depth > 0:
        ch = text[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
        i += 1
    if depth != 0:
        raise ValueError(f'Unbalanced {open_ch}{close_ch} in {context}')
    return i


def _read_swift_ident(text: str, pos: int) -> tuple[str | None, bool, int]:
    """Read an identifier or backtick-escaped identifier at ``pos``."""
    n = len(text)
    if pos >= n:
        return None, False, pos
    if text[pos] == '`':
        end = text.find('`', pos + 1)
        if end == -1:
            raise ValueError('Unterminated backtick identifier in Swift source')
        ident = text[pos + 1:end]
        if not IDENTIFIER.fullmatch(ident):
            return None, True, pos
        return ident, True, end + 1
    if text[pos].isalpha() or text[pos] == '_':
        end = pos + 1
        while end < n and (text[end].isalnum() or text[end] == '_'):
            end += 1
        return text[pos:end], False, end
    return None, False, pos


def _read_swift_attribute(text: str, pos: int, *, context: str) -> int:
    """Consume ``@AttrName`` or ``@AttrName(...)`` starting at ``@``."""
    i = pos + 1
    n = len(text)
    while i < n and (text[i].isalnum() or text[i] in ('_', '.')):
        i += 1
    j = _skip_ws(text, i)
    if j < n and text[j] == '(':
        return _skip_balanced(text, j, '(', ')', context=context)
    return i


def _find_declaration_brace(text: str, pos: int, *, context: str) -> int | None:
    """Find the opening ``{`` of a declaration header starting at ``pos``, skipping balanced brackets."""
    i, n = pos, len(text)
    while i < n:
        ch = text[i]
        if ch == '{':
            return i
        if ch == ';':
            return None
        if ch == '(':
            i = _skip_balanced(text, i, '(', ')', context=context)
            continue
        if ch == '[':
            i = _skip_balanced(text, i, '[', ']', context=context)
            continue
        if ch == '<':
            # Generic angle brackets in inheritance/where clauses; skip if matched before '{'/';'.
            depth = 1
            j = i + 1
            while j < n and depth > 0 and text[j] not in '{};':
                if text[j] == '<':
                    depth += 1
                elif text[j] == '>':
                    depth -= 1
                j += 1
            if depth == 0:
                i = j
                continue
        i += 1
    return None


def _parse_base_types(header: str) -> list[str]:
    """Extract top-level inherited type names from a Swift class header slice after the class name."""
    # Find the top-level ':' introducing the inheritance clause.
    colon = -1
    angle = paren = bracket = 0
    for idx, ch in enumerate(header):
        if ch == '<':
            angle += 1
        elif ch == '>' and angle > 0:
            angle -= 1
        elif ch == '(':
            paren += 1
        elif ch == ')' and paren > 0:
            paren -= 1
        elif ch == '[':
            bracket += 1
        elif ch == ']' and bracket > 0:
            bracket -= 1
        elif ch == ':' and angle == paren == bracket == 0:
            colon = idx
            break
    if colon == -1:
        return []
    clause = header[colon + 1:]
    # Strip trailing top-level 'where ...' clause and split on top-level commas.
    parts: list[str] = []
    buf: list[str] = []
    angle = paren = bracket = 0
    i, n = 0, len(clause)
    while i < n:
        ch = clause[i]
        if angle == paren == bracket == 0 and clause.startswith('where', i):
            prev_ok = i == 0 or not (clause[i - 1].isalnum() or clause[i - 1] == '_')
            nxt_idx = i + 5
            nxt_ok = nxt_idx == n or not (clause[nxt_idx].isalnum() or clause[nxt_idx] == '_')
            if prev_ok and nxt_ok:
                break
        if ch == '<':
            angle += 1
        elif ch == '>' and angle > 0:
            angle -= 1
        elif ch == '(':
            paren += 1
        elif ch == ')' and paren > 0:
            paren -= 1
        elif ch == '[':
            bracket += 1
        elif ch == ']' and bracket > 0:
            bracket -= 1
        elif ch == ',' and angle == paren == bracket == 0:
            parts.append(''.join(buf))
            buf.clear()
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        parts.append(''.join(buf))
    bases: list[str] = []
    for raw in parts:
        # Strip leading attributes such as '@unchecked Sendable'.
        cleaned = re.sub(r'@[\w.]+(?:\([^)]*\))?\s*', '', raw).strip()
        if cleaned:
            bases.append(cleaned.replace('`', ''))
    return bases


def _is_xctest_void_suffix(suffix: str) -> bool:
    """Return True if a Swift method signature suffix between ``)`` and ``{`` is XCTest-compatible Void."""
    rest = suffix.strip()
    if not rest:
        return True
    # Consume optional async / throws / throws(...) / rethrows effects in any valid order.
    while rest:
        m = re.match(r'^(?:async|rethrows|throws(?:\s*\([^)]*\))?)\b\s*', rest)
        if not m:
            break
        rest = rest[m.end():].strip()
    if not rest:
        return True
    if rest.startswith('->'):
        ret = rest[2:].strip()
        return ret in {'Void', 'Swift.Void', '()'} or bool(re.fullmatch(r'\(\s*\)', ret))
    return False


def _scan_swift_top_level_types(
    cleaned: str,
    *,
    context: str,
) -> tuple[list[tuple[str, list[str], bool, str]], list[tuple[str, bool, str]]]:
    """Scan top-level (brace-depth-0) Swift ``class`` and ``extension`` declarations."""
    classes: list[tuple[str, list[str], bool, str]] = []
    extensions: list[tuple[str, bool, str]] = []
    modifiers: list[str] = []
    prev_was_dot = False
    pos, n = 0, len(cleaned)
    while pos < n:
        pos = _skip_ws(cleaned, pos)
        if pos >= n:
            break
        ch = cleaned[pos]
        if ch == '.':
            modifiers.clear()
            prev_was_dot = True
            pos += 1
            continue
        if ch == ';':
            modifiers.clear()
            prev_was_dot = False
            pos += 1
            continue
        if ch == '#':
            word, _, wend = _read_swift_ident(cleaned, pos + 1)
            if word in _SWIFT_DIRECTIVE_WORDS:
                nl = cleaned.find('\n', wend)
                pos = n if nl == -1 else nl + 1
                modifiers.clear()
                prev_was_dot = False
                continue
            modifiers.clear()
            prev_was_dot = False
            pos += 1
            continue
        if ch == '@':
            prev_was_dot = False
            pos = _read_swift_attribute(cleaned, pos, context=context)
            continue
        if ch == '{':
            pos = _skip_balanced(cleaned, pos, '{', '}', context=context)
            modifiers.clear()
            prev_was_dot = False
            continue
        if ch == '(':
            pos = _skip_balanced(cleaned, pos, '(', ')', context=context)
            modifiers.clear()
            prev_was_dot = False
            continue
        if ch == '[':
            pos = _skip_balanced(cleaned, pos, '[', ']', context=context)
            modifiers.clear()
            prev_was_dot = False
            continue
        ident, is_backtick, next_pos = _read_swift_ident(cleaned, pos)
        if ident is None:
            modifiers.clear()
            prev_was_dot = False
            pos += 1
            continue
        if prev_was_dot:
            prev_was_dot = False
            modifiers.clear()
            pos = next_pos
            continue
        if not is_backtick and ident == 'import':
            # Skip single-line ``import [class|struct|enum|protocol|func|var|let] Module.Symbol``
            # so ``import class ...`` cannot be mistaken for a class declaration.
            modifiers.clear()
            semi = cleaned.find(';', next_pos)
            nl = cleaned.find('\n', next_pos)
            candidates = [idx for idx in (semi, nl) if idx != -1]
            pos = (min(candidates) + 1) if candidates else n
            continue
        if not is_backtick and ident in _SWIFT_DECL_MODIFIERS:
            modifiers.append(ident)
            pos = next_pos
            if ident in _SWIFT_ACCESS_MODIFIERS:
                p = _skip_ws(cleaned, pos)
                if p < n and cleaned[p] == '(':
                    pos = _skip_balanced(cleaned, p, '(', ')', context=context)
            continue
        if not is_backtick and ident == 'class':
            is_private = bool(set(modifiers) & {'private', 'fileprivate'})
            modifiers.clear()
            p = _skip_ws(cleaned, next_pos)
            cls_name, _, name_end = _read_swift_ident(cleaned, p)
            if cls_name is None:
                pos = next_pos
                continue
            after_name = _skip_ws(cleaned, name_end)
            is_generic = after_name < n and cleaned[after_name] == '<'
            brace_pos = _find_declaration_brace(cleaned, after_name, context=context)
            if brace_pos is None:
                pos = name_end
                continue
            body_end = _skip_balanced(cleaned, brace_pos, '{', '}', context=context)
            if not is_generic:
                bases = _parse_base_types(cleaned[after_name:brace_pos])
                classes.append((cls_name, bases, is_private, cleaned[brace_pos + 1:body_end - 1]))
            pos = body_end
            continue
        if not is_backtick and ident == 'extension':
            is_private = bool(set(modifiers) & {'private', 'fileprivate'})
            modifiers.clear()
            p = _skip_ws(cleaned, next_pos)
            parts: list[str] = []
            part, _, p_end = _read_swift_ident(cleaned, p)
            if part is None:
                pos = next_pos
                continue
            parts.append(part)
            cur = p_end
            while True:
                q = _skip_ws(cleaned, cur)
                if q < n and cleaned[q] == '.':
                    part, _, cur2 = _read_swift_ident(cleaned, _skip_ws(cleaned, q + 1))
                    if part is None:
                        break
                    parts.append(part)
                    cur = cur2
                else:
                    break
            brace_pos = _find_declaration_brace(cleaned, cur, context=context)
            if brace_pos is None:
                pos = cur
                continue
            body_end = _skip_balanced(cleaned, brace_pos, '{', '}', context=context)
            extensions.append(('.'.join(parts), is_private, cleaned[brace_pos + 1:body_end - 1]))
            pos = body_end
            continue
        modifiers.clear()
        pos = next_pos
    return classes, extensions


def _scan_swift_body_test_methods(body: str, *, default_private: bool, context: str) -> set[str]:
    """Extract direct (brace-depth-0) XCTest-discoverable ``test*()`` instance methods from a type body."""
    methods: set[str] = set()
    modifiers: list[str] = []
    prev_was_dot = False
    pos, n = 0, len(body)
    while pos < n:
        pos = _skip_ws(body, pos)
        if pos >= n:
            break
        ch = body[pos]
        if ch == '.':
            modifiers.clear()
            prev_was_dot = True
            pos += 1
            continue
        if ch == ';':
            modifiers.clear()
            prev_was_dot = False
            pos += 1
            continue
        if ch == '#':
            word, _, wend = _read_swift_ident(body, pos + 1)
            if word in _SWIFT_DIRECTIVE_WORDS:
                nl = body.find('\n', wend)
                pos = n if nl == -1 else nl + 1
                modifiers.clear()
                prev_was_dot = False
                continue
            modifiers.clear()
            prev_was_dot = False
            pos += 1
            continue
        if ch == '@':
            prev_was_dot = False
            pos = _read_swift_attribute(body, pos, context=context)
            continue
        if ch == '{':
            pos = _skip_balanced(body, pos, '{', '}', context=context)
            modifiers.clear()
            prev_was_dot = False
            continue
        if ch == '(':
            pos = _skip_balanced(body, pos, '(', ')', context=context)
            modifiers.clear()
            prev_was_dot = False
            continue
        if ch == '[':
            pos = _skip_balanced(body, pos, '[', ']', context=context)
            modifiers.clear()
            prev_was_dot = False
            continue
        ident, is_backtick, next_pos = _read_swift_ident(body, pos)
        if ident is None:
            modifiers.clear()
            prev_was_dot = False
            pos += 1
            continue
        if prev_was_dot:
            prev_was_dot = False
            modifiers.clear()
            pos = next_pos
            continue
        if not is_backtick and ident == 'class':
            # Inside a type body, ``class func`` / ``class var`` / ``class subscript`` is a type modifier;
            # ``class Nested { ... }`` is a nested class declaration whose body must be skipped.
            peek, peek_bt, _ = _read_swift_ident(body, _skip_ws(body, next_pos))
            if not peek_bt and peek in ({'func', 'var', 'let', 'subscript'} | _SWIFT_DECL_MODIFIERS):
                modifiers.append('class')
                pos = next_pos
                continue
            modifiers.clear()
            pos = next_pos
            continue
        if not is_backtick and ident in _SWIFT_DECL_MODIFIERS:
            modifiers.append(ident)
            pos = next_pos
            if ident in _SWIFT_ACCESS_MODIFIERS:
                p = _skip_ws(body, pos)
                if p < n and body[p] == '(':
                    pos = _skip_balanced(body, p, '(', ')', context=context)
            continue
        if not is_backtick and ident == 'func':
            func_mods = set(modifiers)
            modifiers.clear()
            p = _skip_ws(body, next_pos)
            fn_name, _, name_end = _read_swift_ident(body, p)
            if fn_name is None:
                pos = next_pos
                continue
            after_name = _skip_ws(body, name_end)
            is_generic = False
            if after_name < n and body[after_name] == '<':
                is_generic = True
                after_name = _skip_balanced(body, after_name, '<', '>', context=context)
                after_name = _skip_ws(body, after_name)
            if after_name >= n or body[after_name] != '(':
                pos = name_end
                continue
            paren_end = _skip_balanced(body, after_name, '(', ')', context=context)
            params_text = body[after_name + 1:paren_end - 1].strip()
            brace_pos = _find_declaration_brace(body, paren_end, context=context)
            if brace_pos is None:
                pos = paren_end
                continue
            body_end = _skip_balanced(body, brace_pos, '{', '}', context=context)
            suffix = body[paren_end:brace_pos]
            explicit_private = bool(func_mods & {'private', 'fileprivate'})
            explicit_accessible = bool(func_mods & {'internal', 'public', 'open', 'package'})
            accessible = (not explicit_private) and (not default_private or explicit_accessible)
            if (
                fn_name.startswith('test')
                and IDENTIFIER.fullmatch(fn_name)
                and not is_generic
                and params_text == ''
                and not (func_mods & {'static', 'class'})
                and accessible
                and _is_xctest_void_suffix(suffix)
            ):
                methods.add(fn_name)
            pos = body_end
            continue
        modifiers.clear()
        pos = next_pos
    return methods


def _extract_swift_type_bodies(cleaned_source: str, container: str) -> list[str]:
    pattern = re.compile(rf'\b(?:enum|struct|class|actor)\s+{re.escape(container)}\b[^{{;]*\{{')
    bodies: list[str] = []
    for match in pattern.finditer(cleaned_source):
        depth = 1
        start = match.end()
        pos = start
        n = len(cleaned_source)
        while pos < n and depth > 0:
            ch = cleaned_source[pos]
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
            pos += 1
        if depth != 0:
            raise ValueError(f'Unbalanced braces in Swift container {container!r}')
        bodies.append(cleaned_source[start:pos - 1])
    return bodies


def read_swift_shipping_flag(repo_root: Path, swift_file: str, container: str, flag: str) -> bool:
    """Fail-closed parser for a Swift ``static let <flag> = true|false`` inside ``container``."""
    path = repo_root / swift_file
    if not path.is_file():
        raise ValueError(f'Missing Swift flag source file: {swift_file}')
    cleaned = _strip_swift_comments(path.read_text(encoding='utf-8'), mask_strings=True)
    bodies = _extract_swift_type_bodies(cleaned, container)
    if not bodies:
        raise ValueError(f'Swift container {container!r} not found in {swift_file}')
    decl_re = re.compile(
        rf'(?m)^[^\S\n]*(?:(?:public|internal|package|private|fileprivate|nonisolated)\s+)*'
        rf'static\s+(?:let|var)\s+{re.escape(flag)}\b(?:\s*:\s*Bool)?\s*=\s*([^\n;]+)'
    )
    matches: list[str] = []
    for body in bodies:
        for m in decl_re.finditer(body):
            matches.append(m.group(1).strip())
    if len(matches) != 1:
        raise ValueError(
            f'Expected exactly 1 declaration of {container}.{flag} in {swift_file}, found {len(matches)}'
        )
    value = matches[0]
    if value == 'true':
        return True
    if value == 'false':
        return False
    raise ValueError(f'Non-literal boolean value for {container}.{flag} in {swift_file}: {value!r}')


def _swift_defined_test_methods(repo_root: Path, target: str) -> set[str]:
    """Scan Swift test sources under ``ios/<target>`` for real XCTestCase class & extension methods."""
    target_dir = repo_root / 'ios' / target
    if not target_dir.is_dir():
        raise ValueError(f'Missing Swift test target directory: ios/{target}')
    all_classes: list[tuple[str, list[str], bool, str, str]] = []
    all_extensions: list[tuple[str, bool, str, str]] = []
    for swift_path in sorted(target_dir.rglob('*.swift')):
        rel = swift_path.relative_to(repo_root).as_posix()
        cleaned = _strip_swift_comments(swift_path.read_text(encoding='utf-8'), mask_strings=True)
        classes, extensions = _scan_swift_top_level_types(cleaned, context=rel)
        for cls_name, bases, is_private, body in classes:
            all_classes.append((cls_name, bases, is_private, body, rel))
        for ext_name, is_private, body in extensions:
            all_extensions.append((ext_name, is_private, body, rel))

    # Resolve top-level XCTestCase classes (including transitive subclasses within the target).
    # Private/fileprivate classes are not discoverable by XCTest.
    xctest_roots = {'XCTestCase', 'XCTest.XCTestCase'}
    class_bases: dict[str, set[str]] = {}
    for cls_name, bases, is_private, _, _ in all_classes:
        if not is_private:
            class_bases.setdefault(cls_name, set()).update(bases)
    test_classes: set[str] = set()
    changed = True
    while changed:
        changed = False
        for cls_name, bases in class_bases.items():
            if cls_name not in test_classes and (bases & (xctest_roots | test_classes)):
                test_classes.add(cls_name)
                changed = True

    methods_by_class: dict[str, set[str]] = {cls_name: set() for cls_name in test_classes}
    for cls_name, _, is_private, body, rel in all_classes:
        if not is_private and cls_name in test_classes:
            methods_by_class[cls_name].update(
                _scan_swift_body_test_methods(body, default_private=False, context=rel)
            )
    for ext_name, is_private, body, rel in all_extensions:
        resolved = ext_name
        if '.' in resolved:
            prefix = f'{target}.'
            if not resolved.startswith(prefix) or '.' in resolved[len(prefix):]:
                continue
            resolved = resolved[len(prefix):]
        if resolved in test_classes:
            methods_by_class[resolved].update(
                _scan_swift_body_test_methods(body, default_private=is_private, context=rel)
            )

    # Inherit XCTest methods from non-private XCTestCase superclasses within the same target.
    changed = True
    while changed:
        changed = False
        for cls_name in test_classes:
            for base in class_bases.get(cls_name, ()):
                if base in test_classes:
                    before = len(methods_by_class[cls_name])
                    methods_by_class[cls_name].update(methods_by_class[base])
                    if len(methods_by_class[cls_name]) > before:
                        changed = True

    return {
        f'{target}/{cls_name}/{method}'
        for cls_name, methods in methods_by_class.items()
        for method in methods
    }


@dataclass
class Policy:
    categories: dict[str, str]
    tenths: dict[str, int]
    owners: dict[str, tuple[str, str]]
    rc_buckets: dict[str, str] = field(default_factory=dict)
    dormant_entries: tuple[DormantFlagEntry, ...] = ()

    @property
    def rc_methods(self) -> set[str]:
        return {m for m, bucket in self.rc_buckets.items() if bucket in RC_BUCKETS}

    def rc_set_sha256(self) -> str:
        """Canonical SHA-256 over sorted ``target/class/method\\tbucket\\n`` for all RC methods."""
        lines = ''.join(f'{m}\t{self.rc_buckets[m]}\n' for m in sorted(self.rc_methods))
        return hashlib.sha256(lines.encode('utf-8')).hexdigest()

    def dormant_set_sha256(self) -> str:
        """Canonical SHA-256 over sorted dormant shipping-flag entries."""
        lines = ''.join(
            f'{e.feature_flag}\t{e.method}\t{e.swift_file}\t{e.container}\n'
            for e in sorted(self.dormant_entries, key=lambda x: (x.feature_flag, x.method, x.swift_file, x.container))
        )
        return hashlib.sha256(lines.encode('utf-8')).hexdigest()

    @classmethod
    def load(cls, directory=DATA):
        directory = Path(directory)
        categories, tenths, owners, rc_buckets = {}, {}, {}, {}
        for target, suite, name, category, seconds, why in rows(directory / 'reviewed-tests.tsv',
                                                               'target class method category median_s why'):
            method = check_method(f'{target}/{suite}/{name}')
            if (not why or method in categories or category not in {'GATING', 'NIGHTLY', 'DELETE'}
                    or not re.fullmatch(r'(0|[1-9][0-9]*)\.[0-9]', seconds)):
                raise ValueError(f'Invalid or duplicate classification: {method}')
            categories[method] = category
            tenths[method] = int(seconds.replace('.', ''))
        for method, kind, owner in rows(directory / 'test-owners.tsv', 'method disposition owner'):
            check_method(method)
            if method in owners or kind not in {'external', 'fixture', 'retired', 'retained-nightly'} or not owner:
                raise ValueError(f'Invalid or duplicate owner: {method}')
            if kind == 'retired':
                if method == owner or categories.get(method) != 'NIGHTLY' or categories.get(owner) != 'NIGHTLY':
                    raise ValueError(f'Retired row needs its separately reviewed successor: {method}')
            elif kind == 'retained-nightly':
                if categories.get(method) != 'DELETE':
                    raise ValueError(f'Retention needs its historical deletion proposal: {method}')
                categories[method] = 'NIGHTLY'
            elif method in categories:
                raise ValueError(f'Owner overrides a reviewed classification: {method}')
            owners[method] = (kind, owner)
        if 'DELETE' in categories.values():
            raise ValueError('Historical deletion proposal lacks its reviewed disposition')
        gating = {m for m, c in categories.items() if c == 'GATING'}
        for target, suite, name, bucket, seconds, evidence in rows(directory / 'rc-candidate-set.tsv',
                                                                   'target class method bucket median_s evidence'):
            method = check_method(f'{target}/{suite}/{name}')
            if (not evidence or method in rc_buckets or bucket not in ALL_RC_BUCKETS
                    or not re.fullmatch(r'(0|[1-9][0-9]*)\.[0-9]', seconds)):
                raise ValueError(f'Invalid or duplicate RC candidate row: {method}')
            rc_buckets[method] = bucket
        if set(rc_buckets) != gating:
            missing = sorted(gating - set(rc_buckets))
            extra = sorted(set(rc_buckets) - gating)
            raise ValueError(f'RC candidate set does not match reviewed GATING set (missing={missing[:5]}, extra={extra[:5]})')
        rc_selected = {m for m, bucket in rc_buckets.items() if bucket in RC_BUCKETS}
        if not all(any(m.startswith(t + '/') for m in rc_selected) for t in TARGETS):
            raise ValueError('Missing RC candidate policy for a target')

        dormant_entries: list[DormantFlagEntry] = []
        dormant_path = directory / DORMANT_FILE
        if dormant_path.exists():
            seen_dormant: set[str] = set()
            for flag, target, suite, name, swift_file, container in rows(
                dormant_path, 'feature_flag target class method swift_file container',
            ):
                method = check_method(f'{target}/{suite}/{name}')
                if (
                    not IDENTIFIER.fullmatch(flag)
                    or not IDENTIFIER.fullmatch(container)
                    or not swift_file.startswith('ios/')
                    or method in seen_dormant
                ):
                    raise ValueError(f'Invalid or duplicate dormant flag entry: {flag} {method}')
                if method not in rc_buckets:
                    raise ValueError(
                        f'Dormant guarded method {method} (flag {flag}) is missing from rc-candidate-set.tsv '
                        'and cannot be deleted even while the flag is off'
                    )
                seen_dormant.add(method)
                dormant_entries.append(DormantFlagEntry(flag, method, swift_file, container))
            if not dormant_entries:
                raise ValueError(f'{DORMANT_FILE} is empty')
        elif directory.resolve() == DATA.resolve():
            raise ValueError(f'Missing required {DORMANT_FILE}')
        return cls(categories, tenths, owners, rc_buckets, tuple(dormant_entries))

    def verify_dormant_shipping_flags(
        self,
        repo_root: Path = REPO_ROOT,
        *,
        selected_rc: set[str] | None = None,
        check_swift_sources: bool = True,
    ) -> dict[str, bool]:
        """Verify shipping flags in Swift source against actual RC selection.

        - Fails closed if any flag declaration cannot be parsed unambiguously.
        - Fails closed if any dormant method was deleted from manifests or Swift
          XCTest sources (even when the flag is still ``false``).
        - When a flag is ``true``, requires every mapped method to be in
          ``selected_rc`` (defaults to ``self.rc_methods``), listing every
          missing full method ID on failure.
        """
        if not self.dormant_entries:
            raise ValueError('No dormant shipping flag entries loaded')
        effective_rc = self.rc_methods if selected_rc is None else set(selected_rc)

        by_flag: dict[tuple[str, str, str], list[str]] = {}
        for entry in self.dormant_entries:
            if entry.method not in self.rc_buckets or entry.method not in self.categories:
                raise ValueError(f'Dormant guarded method missing from manifest: {entry.method}')
            by_flag.setdefault((entry.feature_flag, entry.swift_file, entry.container), []).append(entry.method)

        if check_swift_sources:
            by_target: dict[str, set[str]] = {}
            for entry in self.dormant_entries:
                target = entry.method.split('/', 1)[0]
                if target not in by_target:
                    by_target[target] = _swift_defined_test_methods(repo_root, target)
            missing_source = sorted(
                entry.method
                for entry in self.dormant_entries
                if entry.method not in by_target[entry.method.split('/', 1)[0]]
            )
            if missing_source:
                raise ValueError(
                    'Dormant guarded XCTest method(s) deleted from Swift source '
                    f'(forbidden even while shipping flag is off): {", ".join(missing_source)}'
                )

        states: dict[str, bool] = {}
        errors: list[str] = []
        for (flag, swift_file, container), methods in sorted(by_flag.items()):
            enabled = read_swift_shipping_flag(repo_root, swift_file, container, flag)
            states[flag] = enabled
            if enabled:
                missing = sorted(m for m in methods if m not in effective_rc)
                if missing:
                    errors.append(
                        f'{container}.{flag} is enabled in {swift_file}, but {len(missing)} required RC '
                        f'method(s) are missing from the RC selection: {", ".join(missing)}'
                    )
        if errors:
            raise ValueError('; '.join(errors))
        return states

    def verify_swift_inventory(self, repo_root: Path = REPO_ROOT) -> dict[str, set[str]]:
        """Cross-check applicable ``ios/ci/*.tsv`` rows against Swift XCTest sources on Linux.

        Textual scanning catches method rename/deletion drift on PRs without
        booting a Mac simulator; compiled enumeration in ``ios-gate`` remains
        the RC authority.
        """
        defined_by_target = {target: _swift_defined_test_methods(repo_root, target) for target in TARGETS}
        defined = set().union(*defined_by_target.values())

        retired = {m for m, (kind, _) in self.owners.items() if kind == 'retired'}
        reappeared = sorted(retired & defined)
        if reappeared:
            raise ValueError(
                f'Retired XCTest method(s) reappeared in Swift source: {", ".join(reappeared)}'
            )

        expected_sources: dict[str, list[str]] = {}
        for method in sorted(self.categories):
            if method not in retired:
                expected_sources.setdefault(method, []).append('reviewed-tests.tsv')
        for method, (kind, owner) in sorted(self.owners.items()):
            if kind == 'retired':
                expected_sources.setdefault(owner, []).append(f'test-owners.tsv (successor of {method})')
            else:
                expected_sources.setdefault(method, []).append(f'test-owners.tsv ({kind})')
        for method in sorted(self.rc_buckets):
            expected_sources.setdefault(method, []).append('rc-candidate-set.tsv')
        for entry in sorted(self.dormant_entries, key=lambda e: e.method):
            expected_sources.setdefault(entry.method, []).append(f'{DORMANT_FILE} ({entry.feature_flag})')

        missing = [
            f'{method} [{", ".join(files)}]'
            for method, files in sorted(expected_sources.items())
            if method not in defined
        ]
        if missing:
            raise ValueError(
                'ios/ci TSV method(s) missing from Swift XCTest sources '
                f'({len(missing)}): {"; ".join(missing)}'
            )
        return defined_by_target

    def _class_median_tenths(self) -> dict[tuple[str, str], int]:
        """Deterministic integer median ``tenths`` per ``(target, class)`` across reviewed methods."""
        by_class: dict[tuple[str, str], list[int]] = {}
        for method, weight in self.tenths.items():
            target, cls, _ = method.split('/')
            by_class.setdefault((target, cls), []).append(weight)
        medians: dict[tuple[str, str], int] = {}
        for key, values in by_class.items():
            ordered = sorted(values)
            mid = len(ordered) // 2
            medians[key] = (
                ordered[mid]
                if len(ordered) % 2 == 1
                else (ordered[mid - 1] + ordered[mid]) // 2
            )
        return medians

    def _method_tenths(self, method: str, class_medians: dict[tuple[str, str], int]) -> int:
        if method in self.tenths:
            return self.tenths[method]
        target, cls, _ = method.split('/')
        if (target, cls) in class_medians:
            return max(1, class_medians[(target, cls)])
        return UNREVIEWED_DEFAULT_TENTHS

    def select(self, catalogs, pr_required, event, scope, *, planner_version: int = PLANNER_VERSION):
        if type(planner_version) is not int or planner_version not in SUPPORTED_PLANNER_VERSIONS:
            raise ValueError(f'Unsupported iOS gate planner_version: {planner_version!r}')
        if scope not in SHARDS:
            raise ValueError(f'Unknown iOS gate scope: {scope!r}')
        if event not in MODE_EVENTS[scope]:
            raise ValueError(f'Unauthorized event {event!r} for iOS gate mode {scope!r}')
        if pr_required:
            raise ValueError(f'Unexpected PR method override for {scope!r} mode')
        if set(catalogs) != set(TARGETS):
            raise ValueError('Need both compiled target catalogs')
        enabled = set()
        for target, methods in catalogs.items():
            if (not methods or len(set(methods)) != len(methods)
                    or any(check_method(m).split('/')[0] != target for m in methods)):
                raise ValueError(f'Duplicate, empty or misassigned compiled catalog: {target}')
            enabled.update(methods)
        groups = {kind: {m for m, (k, _) in self.owners.items() if k == kind}
                  for kind in ('retired', 'external', 'fixture')}
        if groups['retired'] & enabled:
            raise ValueError(f'Retired name reappeared: {sorted(groups["retired"] & enabled)}')
        unexpected = (self.categories.keys() | self.owners.keys() | self.rc_buckets.keys()) - enabled - groups['retired']
        if unexpected:
            raise ValueError(f'Reviewed or RC methods missing from compiled targets: {sorted(unexpected)}')
        unknown = enabled - self.categories.keys() - self.owners.keys()
        selected = self.rc_methods | unknown
        non_rc_active = enabled - selected - groups['external']

        num_shards = SHARDS[scope]
        shards = [[] for _ in range(num_shards)]
        loads = [0] * num_shards
        if planner_version == 1:
            # Legacy v1 planner (pre-PR #5673): exact bit-for-bit reproduction so trusted
            # ios-gate-verdict on master can verify older master commits and optional-pr bases.
            for method in sorted(selected, key=lambda m: (-self.tenths.get(m, 10), m)):
                index = min(range(num_shards), key=lambda i: (loads[i], len(shards[i]), i))
                shards[index].append(method)
                loads[index] += max(1, self.tenths.get(method, 10))
        else:
            class_medians = self._class_median_tenths()
            raw_weights = {m: self._method_tenths(m, class_medians) for m in selected}
            load_weights = {m: max(1, w) for m, w in raw_weights.items()}
            total_method_tenths = sum(load_weights.values())

            # Identify the num_shards slowest individual methods before secondary-target grouping
            # so co-location never bundles two top-N slowest methods onto the same shard.
            top_methods = frozenset(sorted(selected, key=lambda m: (-raw_weights[m], m))[:num_shards])

            # Co-locate small secondary targets (e.g. AvibeSheetFixtureTests) onto one shard
            # with an explicit target-launch overhead so other shards skip an extra xcodebuild
            # + simulator install invocation. Automatically falls back to individual packing when
            # co-locating would bundle >1 top-N method, leave fewer units than shards, or exceed
            # one shard's fair share.
            primary_target = TARGETS[0]
            secondary_by_target: dict[str, list[str]] = {}
            for target in TARGETS:
                if target == primary_target:
                    continue
                target_methods = sorted(
                    (m for m in selected if m.startswith(target + '/')),
                    key=lambda m: (-raw_weights[m], m),
                )
                if target_methods:
                    secondary_by_target[target] = target_methods

            overhead_targets: set[str] = set()
            remaining_units = len(selected)
            total_overhead = 0
            for target, target_methods in secondary_by_target.items():
                if sum(1 for m in target_methods if m in top_methods) > 1:
                    continue
                target_load = sum(load_weights[m] for m in target_methods)
                units_if_grouped = remaining_units - len(target_methods) + 1
                fair_share = (
                    total_method_tenths + total_overhead + SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS
                ) // num_shards
                if (
                    units_if_grouped >= num_shards
                    and (SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS + target_load) <= fair_share
                ):
                    overhead_targets.add(target)
                    remaining_units = units_if_grouped
                    total_overhead += SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS

            units: list[tuple[int, int, int, str, list[str]]] = []
            grouped_methods: set[str] = set()
            for target in sorted(overhead_targets):
                target_methods = secondary_by_target[target]
                grouped_methods.update(target_methods)
                unit_load = SECONDARY_TARGET_LAUNCH_OVERHEAD_TENTHS + sum(load_weights[m] for m in target_methods)
                raw_sum = sum(raw_weights[m] for m in target_methods)
                rank = 0 if top_methods.intersection(target_methods) else 1
                units.append((rank, unit_load, raw_sum, target_methods[0], target_methods))
            for method in sorted(selected - grouped_methods):
                rank = 0 if method in top_methods else 1
                units.append((rank, load_weights[method], raw_weights[method], method, [method]))

            # Longest estimated duration first. Break ties by number of methods so
            # the many 0.0s samples do not all incur XCTest overhead on one worker.
            for _rank, unit_load, _raw_sum, _key, unit_methods in sorted(
                units, key=lambda u: (u[0], -u[1], -u[2], u[3]),
            ):
                index = min(range(num_shards), key=lambda i: (loads[i], len(shards[i]), i))
                shards[index].extend(unit_methods)
                loads[index] += unit_load
        if not all(shards):
            raise ValueError('Empty XCTest shard')
        return {
            'shards': shards,
            'estimated_tenths': loads,
            'rc_candidate_count': len(self.rc_methods),
            'rc_set_sha256': self.rc_set_sha256(),
            'dormant_set_sha256': self.dormant_set_sha256(),
            'unreviewed_gating': sorted(unknown),
            'non_rc_active_count': len(non_rc_active),
            'retired': sorted(groups['retired']),
            'external': sorted(groups['external']),
        }
