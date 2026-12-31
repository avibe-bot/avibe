import { describe, expect, it } from 'vitest';
import { unified } from 'unified';
import remarkParse from 'remark-parse';
import remarkGfm from 'remark-gfm';
import remarkBreaks from 'remark-breaks';
import remarkRehype from 'remark-rehype';

import type { WorkbenchMessage } from '@/context/ApiContext';

import {
  buildLocalFindMatches,
  findFlatIndexForAnchor,
  mergeFindMatches,
  pickInitialFlatIndex,
  rehypeFindHighlights,
  resolveMatchAtIndex,
  splitTextByFindRanges,
  splitTextForFind,
  stepFindIndex,
  totalFindMatches,
} from './chatFind';

function makeMsg(
  id: string,
  text: string,
  overrides: Partial<WorkbenchMessage> = {},
): WorkbenchMessage {
  return {
    id,
    scope_id: 'avibe::project::p1',
    session_id: 'ses_1',
    platform: 'avibe',
    author: 'agent',
    type: 'result',
    source: 'agent',
    author_id: null,
    author_name: null,
    native_message_id: null,
    parent_native_message_id: null,
    text,
    content: {},
    metadata: {},
    created_at: '2026-11-29T10:00:00Z',
    updated_at: '2026-11-29T10:00:00Z',
    delivered_at: '2026-11-29T10:00:00Z',
    read_at: null,
    ...overrides,
  };
}

describe('rendered Markdown Find matching parity', () => {
  it('matches phrases spanning inline formatting and ignores Markdown syntax & hidden URLs', () => {
    const boldLink = makeMsg('m1', 'go **now** and See [docs](https://example.com/secretword) now');
    expect(buildLocalFindMatches([boldLink], 'go now and See docs now', true)).toEqual([
      { message_id: 'm1', count: 1 },
    ]);
    expect(buildLocalFindMatches([boldLink], 'go now', true)).toEqual([{ message_id: 'm1', count: 1 }]);
    expect(buildLocalFindMatches([boldLink], 'docs now', true)).toEqual([{ message_id: 'm1', count: 1 }]);
    expect(buildLocalFindMatches([boldLink], '**', true)).toEqual([]);
    expect(buildLocalFindMatches([boldLink], 'secretword', true)).toEqual([]);

    const refLink = makeMsg('m2', 'Read [guide][1]\n\n[1]: https://secretword.example');
    expect(buildLocalFindMatches([refLink], 'guide', true)).toEqual([{ message_id: 'm2', count: 1 }]);
    expect(buildLocalFindMatches([refLink], 'secretword', true)).toEqual([]);

    const cjkBold = makeMsg('m3', '1. **会话内查找**：高亮当前对话');
    expect(buildLocalFindMatches([cjkBold], '查找：高亮', true)).toEqual([{ message_id: 'm3', count: 1 }]);

    const fence = makeMsg('m4', '```typescript_info\nconst x = "**stars**";\n```');
    expect(buildLocalFindMatches([fence], 'typescript_info', true)).toEqual([]);
    expect(buildLocalFindMatches([fence], '**', true)).toEqual([{ message_id: 'm4', count: 2 }]);

    // Raw HTML blocks and inline HTML render as escaped literal text in ReactMarkdown.
    const rawHtml = makeMsg('m5', '<div>release needle</div>\n\nbefore <span>raw</span> after');
    expect(buildLocalFindMatches([rawHtml], 'release needle', true)).toEqual([{ message_id: 'm5', count: 1 }]);
    expect(buildLocalFindMatches([rawHtml], '<span>raw</span>', true)).toEqual([{ message_id: 'm5', count: 1 }]);
  });

  it('includes visible labels of non-proxy images and excludes proxy media images', () => {
    const msg = makeMsg(
      'm_img',
      'See ![diagram](https://cdn.example/a.png), ![](https://cdn.example/pic.png), and ![hidden](/api/media/tok123)',
    );
    expect(buildLocalFindMatches([msg], 'diagram', true)).toEqual([{ message_id: 'm_img', count: 1 }]);
    expect(buildLocalFindMatches([msg], 'pic.png', true)).toEqual([{ message_id: 'm_img', count: 1 }]);
    expect(buildLocalFindMatches([msg], 'hidden', true)).toEqual([]);
    expect(buildLocalFindMatches([msg], 'tok123', true)).toEqual([]);
  });

  it('skips mention chips, secret request cards, and citation badges so counts match rendered marks', () => {
    const msg = makeMsg(
      'm_widgets',
      '@<bot:main> check main, enter $<OPENAI_KEY>, read [cited.example](https://cited.example/1)',
      {
        content: {
          references: [{ kind: 'bot', handle: 'main', display_name: 'Main Bot' }],
          citations: [{ index: 1, url: 'https://cited.example/1', label: 'cited.example' }],
        },
      },
    );
    expect(buildLocalFindMatches([msg], 'main', true)).toEqual([{ message_id: 'm_widgets', count: 1 }]);
    expect(buildLocalFindMatches([msg], 'OPENAI_KEY', true)).toEqual([]);
    expect(buildLocalFindMatches([msg], 'cited.example', true)).toEqual([]);
  });

  it('does not concatenate lines across <br> softBreaks in user messages', () => {
    const userMsg = makeMsg('m_u', '发布\n说明', { author: 'user', type: 'user', source: 'user' });
    expect(buildLocalFindMatches([userMsg], '发布说明', true)).toEqual([]);
    expect(buildLocalFindMatches([userMsg], '发布', true)).toEqual([{ message_id: 'm_u', count: 1 }]);
    expect(buildLocalFindMatches([userMsg], '说明', true)).toEqual([{ message_id: 'm_u', count: 1 }]);
  });

  it('excludes result_footer, valid health-request notify cards, and hidden harness rows', () => {
    const footerMsg = makeMsg('m1', 'Done.\n\n✅ ⏱️ 12s · 🪙 1.4k tok', {
      content: { result_footer: '✅ ⏱️ 12s · 🪙 1.4k tok' },
    });
    expect(buildLocalFindMatches([footerMsg], 'Done.', true)).toEqual([{ message_id: 'm1', count: 1 }]);
    expect(buildLocalFindMatches([footerMsg], '1.4k', true)).toEqual([]);

    const validHealth = makeMsg('m2', 'raw health body', {
      author: 'harness',
      type: 'notify',
      metadata: {
        mobile_request: {
          id: `mreq_${'a1b2c3d4'.repeat(4)}`,
          operation: 'health.connect',
          state: 'queued',
          created_at: '2026-11-29T10:00:00Z',
          expires_at: '2026-11-29T10:15:00Z',
          requires_user: true,
          metrics: ['steps'],
        },
      },
    });
    expect(buildLocalFindMatches([validHealth], 'raw health body', true)).toEqual([]);

    const malformedHealth = makeMsg('m2b', 'visible fallback pill', {
      author: 'harness',
      type: 'notify',
      metadata: { mobile_request: { id: 'req_1' } },
    });
    expect(buildLocalFindMatches([malformedHealth], 'visible fallback pill', true)).toEqual([
      { message_id: 'm2b', count: 1 },
    ]);

    const harnessMsg = makeMsg('m3', 'scheduled check', {
      author: 'harness',
      type: 'harness',
      source: 'harness',
    });
    expect(buildLocalFindMatches([harnessMsg], 'scheduled check', true)).toEqual([
      { message_id: 'm3', count: 1 },
    ]);
    expect(buildLocalFindMatches([harnessMsg], 'scheduled check', false)).toEqual([]);

    // The input a Retry press admits draws no row, so Find never lands on it.
    const retryMsg = makeMsg('m4', 'Retried', { author: 'harness', type: 'harness', source: 'harness', author_name: 'retry' });
    expect(buildLocalFindMatches([retryMsg], 'Retried', true)).toEqual([]);
    // Nor on what a Session goes on with by itself after a failed run.
    expect(buildLocalFindMatches([{ ...retryMsg, author_name: 'failure_continuation' }], 'Retried', true)).toEqual([]);
  });

  it('keeps zero-false-negative prefilter parity on HTML entities, inline markup, image prefix, and contextual Greek sigma', () => {
    const msgs = [
      makeMsg('m_entity', 'Check A &amp; B carefully'),
      makeMsg('m_split', 'Run **de**ploy_script now'),
      makeMsg('m_img', 'Look: ![diagram](https://cdn.example/pic.png)'),
      makeMsg('m_sigma', 'Greek Σ**Α** word'),
      makeMsg('m_codespan_nl', 'Inline code `hello\nworld` and `foo\r\nbar` here'),
      makeMsg('m_miss', 'Completely unrelated prose without target terms'),
    ];
    expect(buildLocalFindMatches(msgs, 'A & B', true)).toEqual([{ message_id: 'm_entity', count: 1 }]);
    expect(buildLocalFindMatches(msgs, 'deploy', true)).toEqual([{ message_id: 'm_split', count: 1 }]);
    expect(buildLocalFindMatches(msgs, '🖼 diagram', true)).toEqual([{ message_id: 'm_img', count: 1 }]);
    expect(buildLocalFindMatches(msgs, 'σα', true)).toEqual([{ message_id: 'm_sigma', count: 1 }]);
    expect(buildLocalFindMatches(msgs, 'hello world', true)).toEqual([{ message_id: 'm_codespan_nl', count: 1 }]);
    expect(buildLocalFindMatches(msgs, 'foo bar', true)).toEqual([{ message_id: 'm_codespan_nl', count: 1 }]);
    expect(buildLocalFindMatches(msgs, 'nonexistent-needle', true)).toEqual([]);
  });

  it('bails out of prefilter for non-proxy image synthesis, reference-style images, and GFM footnotes', () => {
    // Use fresh message objects per query so renderedBlocksCache does not bypass canRawTextMatchQuery.
    // 1. Non-proxy image synthesizes `🖼 ` (space not present before alt in raw Markdown).
    expect(
      buildLocalFindMatches([makeMsg('m_img_space', '![diagram](https://cdn.example/pic.png)')], ' diagram', true),
    ).toEqual([{ message_id: 'm_img_space', count: 1 }]);

    // 2. Angle-bracket URL with space is percent-encoded (`%20`) in rendered fallback label.
    expect(
      buildLocalFindMatches([makeMsg('m_img_pct', '![](<https://cdn.example/hello world.png>)')], '%20', true),
    ).toEqual([{ message_id: 'm_img_pct', count: 1 }]);

    // 3. Reference-style image renders URL label inline before trailing prose.
    expect(
      buildLocalFindMatches(
        [
          makeMsg(
            'm_img_ref',
            'See ![][pic] for details.\n\n[pic]: https://cdn.example/architecture.png',
          ),
        ],
        'architecture.png for',
        true,
      ),
    ).toEqual([{ message_id: 'm_img_ref', count: 1 }]);

    // 4. GFM footnotes synthesize `Footnotes`, `1`, and `↩` that do not appear in raw Markdown.
    const footnoteText = 'Alpha[^note]\n\n[^note]: Footnote body';
    expect(buildLocalFindMatches([makeMsg('m_fn_heading', footnoteText)], 'Footnotes', true)).toEqual([
      { message_id: 'm_fn_heading', count: 1 },
    ]);
    expect(buildLocalFindMatches([makeMsg('m_fn_num', footnoteText)], '1', true)).toEqual([
      { message_id: 'm_fn_num', count: 1 },
    ]);
    expect(buildLocalFindMatches([makeMsg('m_fn_backref', footnoteText)], '↩', true)).toEqual([
      { message_id: 'm_fn_backref', count: 1 },
    ]);
  });

  it('excludes stripped leading ❌ from brokeOff notify Find counts while keeping inner and non-brokeOff ❌', () => {
    const failedMeta = { event: 'backend_failure', backend: 'vibey', failure_id: 'turn:t1', turn_id: 't1' };
    const brokeOffSingle = makeMsg('m_bo_1', '❌ 这个对话的历史记录打不开了。', {
      type: 'notify', author: 'agent', source: 'agent', metadata: failedMeta,
    });
    const brokeOffVs16 = makeMsg('m_bo_vs16', '❌\uFE0F  连接断了。', {
      type: 'notify', author: 'agent', source: 'agent', metadata: failedMeta,
    });
    const brokeOffInner = makeMsg('m_bo_inner', '❌ 第一句 ❌ 第二句', {
      type: 'notify', author: 'agent', source: 'agent', metadata: failedMeta,
    });
    const brokeOffEmpty = makeMsg('m_bo_empty', '❌   ', {
      type: 'notify', author: 'agent', source: 'agent', metadata: failedMeta,
    });
    const plainNotify = makeMsg('m_plain', '❌ 提醒事项', {
      type: 'notify', author: 'agent', source: 'agent', metadata: {},
    });
    const workspaceNotice = makeMsg('m_ws', '❌ 其他会话失败', {
      type: 'notify', author: 'agent', source: 'agent', metadata: failedMeta,
      content: { failure_source: { session_id: 'ses_other' } },
    });
    const quotaNotice = makeMsg('m_quota', '❌ 额度用完了', {
      type: 'notify', author: 'agent', source: 'agent', metadata: failedMeta,
      content: { quota_notice: { source: 'claude', waiting: true, reset_at: null } },
    });
    const replayedNotice = makeMsg('m_replayed', '❌ 重启前断了', {
      type: 'notify', author: 'agent', source: 'agent', metadata: { ...failedMeta, replayed: true },
    });

    const all = [
      brokeOffSingle, brokeOffVs16, brokeOffInner, brokeOffEmpty,
      plainNotify, workspaceNotice, quotaNotice, replayedNotice,
    ];
    expect(buildLocalFindMatches(all, '❌', true)).toEqual([
      { message_id: 'm_bo_inner', count: 1 },
      { message_id: 'm_plain', count: 1 },
      { message_id: 'm_ws', count: 1 },
      { message_id: 'm_quota', count: 1 },
      { message_id: 'm_replayed', count: 1 },
    ]);
    expect(buildLocalFindMatches([brokeOffSingle], '历史记录', true)).toEqual([
      { message_id: 'm_bo_1', count: 1 },
    ]);
    expect(buildLocalFindMatches([brokeOffVs16], '连接断了', true)).toEqual([
      { message_id: 'm_bo_vs16', count: 1 },
    ]);
    expect(buildLocalFindMatches([brokeOffEmpty], '❌', true)).toEqual([]);
  });
});

describe('mergeFindMatches & navigation indexing', () => {
  it('merges unloaded server matches with live local counts without losing chronological order', () => {
    const server = [
      { message_id: 'm_old', count: 2 },
      { message_id: 'm_1', count: 1 },
      { message_id: 'm_2', count: 3 },
    ];
    const local = [
      { message_id: 'm_1', count: 2 },
      { message_id: 'm_3', count: 1 },
    ];
    const loaded = new Set(['m_1', 'm_2', 'm_3']);

    const merged = mergeFindMatches(server, local, loaded);
    expect(merged).toEqual([
      { message_id: 'm_old', count: 2 },
      { message_id: 'm_1', count: 2 },
      { message_id: 'm_3', count: 1 },
    ]);
    expect(totalFindMatches(merged)).toBe(5);
    expect(pickInitialFlatIndex(merged, loaded)).toBe(4);
    expect(resolveMatchAtIndex(merged, 0)).toEqual({
      messageId: 'm_old',
      occurrenceInMessage: 0,
      globalIndex: 1,
    });
    expect(findFlatIndexForAnchor(merged, { messageId: 'm_1', occurrenceInMessage: 1 })).toBe(3);
  });

  it('wraps around smoothly on next/previous stepping', () => {
    expect(stepFindIndex(0, 4, -1)).toBe(3);
    expect(stepFindIndex(3, 4, 1)).toBe(0);
    expect(stepFindIndex(1, 4, 1)).toBe(2);
    expect(stepFindIndex(-1, 4, -1)).toBe(3);
    expect(stepFindIndex(0, 0, 1)).toBe(-1);
  });

  it('splits plain text cleanly including Unicode case-folding length changes (Turkish İ)', () => {
    expect(buildLocalFindMatches([makeMsg('m_ci', 'Release release RELEASE')], 'release', true)).toEqual([
      { message_id: 'm_ci', count: 3 },
    ]);
    expect(splitTextForFind('Check release and RELEASE!', 'release', 1)).toEqual([
      { text: 'Check ', kind: 'plain' },
      { text: 'release', kind: 'match' },
      { text: ' and ', kind: 'plain' },
      { text: 'RELEASE', kind: 'active' },
      { text: '!', kind: 'plain' },
    ]);
    // Turkish capital dotted I (`İ` -> `i̇` length 1 -> 2) must not misalign following matches.
    expect(splitTextForFind('İstanbul release', 'release', 0)).toEqual([
      { text: 'İstanbul ', kind: 'plain' },
      { text: 'release', kind: 'active' },
    ]);
    // Greek contextual final sigma (`ΟΣ` -> `ος`) matches whole-string lowercasing parity with Python.
    expect(splitTextForFind('ΚΟΣΜΟΣ', 'ος', 0)).toEqual([
      { text: 'ΚΟΣΜ', kind: 'plain' },
      { text: 'ΟΣ', kind: 'active' },
    ]);
    expect(splitTextByFindRanges('🖼 arch diagram', [{ start: 3, end: 15, active: true }])).toEqual([
      { text: '🖼 ', kind: 'plain' },
      { text: 'arch diagram', kind: 'active' },
    ]);
  });
});

describe('rehypeFindHighlights', () => {
  type TestNode = {
    type: string;
    tagName?: string;
    value?: string;
    properties?: Record<string, unknown>;
    children?: TestNode[];
  };

  function collectMarks(node: TestNode, out: Array<{ state: string; text: string }> = []) {
    if (node.type === 'element' && node.tagName === 'mark') {
      const text = (node.children ?? []).map((c) => c.value ?? '').join('');
      out.push({ state: String(node.properties?.['data-chat-find-mark'] ?? ''), text });
    }
    for (const child of node.children ?? []) collectMarks(child, out);
    return out;
  }

  it('highlights matches across inline formatting while respecting <br> boundaries and Turkish İ', () => {
    const proc = unified()
      .use(remarkParse)
      .use(remarkGfm)
      .use(remarkBreaks)
      .use(remarkRehype)
      .use(rehypeFindHighlights('release', 1));

    const mdast = proc.parse('İstanbul **re**lease and [release](https://release.example)\n\nre\nlease');
    const hast = proc.runSync(mdast) as unknown as TestNode;
    const marks = collectMarks(hast);

    // First match spans `**re**` + `lease` (two passive marks); second match is active inside link label;
    // `re\nlease` separated by <br> must NOT match.
    expect(marks).toEqual([
      { state: 'match', text: 're' },
      { state: 'match', text: 'lease' },
      { state: 'active', text: 'release' },
    ]);
  });
});

describe('buildLocalFindMatches with plain-text fallback', () => {
  it('counts matches directly in plain text for very large or deeply nested messages', () => {
    const messages = [
      makeMsg('large-table', `${'|a'.repeat(1_000)}|\n${'|-'.repeat(1_000)}|\n${'|\n'.repeat(2_000)}needle`),
      makeMsg('deep-quotes', `${'>'.repeat(32_000)} needle and needle`),
      makeMsg('deep-lists', `${'- '.repeat(16_000)}needle`),
    ];
    expect(buildLocalFindMatches(messages, 'needle', false)).toEqual([
      { message_id: 'large-table', count: 1 },
      { message_id: 'deep-quotes', count: 2 },
      { message_id: 'deep-lists', count: 1 },
    ]);
  });
});
