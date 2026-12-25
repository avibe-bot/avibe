// 余额, proposed: the cases the owner has not seen, each to be laid beside the page he approved
// (ui/design: models/balance/relay, models/balance/direct). Pictures for his decision; the kit redraws
// the page only until the builder has put what he nods to into the shipped component.
// Every host, source name, amount, limit and date is made up. The keys are cast so that each picture
// agrees with the engine's rule: a balance is old only when every key that told it failed.
import type { ReactNode } from 'react';

import { frames, type FrameSpec } from '../../frame';
import { type CaseProvider, type CaseSource, DirectCase, RelayCase } from '../../kit/balance-cases';
import { workbenchFixtures } from '../workbench/fixtures';

const fixtures = workbenchFixtures();
const REFUSED = '这把密钥被拒绝了';
/** The sentence that ships today, for the form that ships today. */
const REFUSED_SHIPPED = '供应商拒绝了这把密钥';

const picture = (name: string, title: string, height: number, live: ReactNode): FrameSpec => ({
  name,
  title: `余额 · ${title}`,
  width: 390,
  height,
  status: 'proposed',
  themes: ['light'],
  route: '/agents',
  fixtures,
  render: () => (
    <div className="fixed inset-0 overflow-hidden bg-background text-foreground">
      <div className="relative w-full border-b border-border px-4 py-3 page-glow-console">{live}</div>
    </div>
  ),
});

// ----- A relay with five sources, five keys -----

const claude: CaseSource = { vendor: 'anthropic', name: 'Claude', models: 'claude-opus-5-6 等 4 个', today: '$9.82', month: '$301.15' };
const gpt: CaseSource = { vendor: 'openai', name: 'GPT', models: 'gpt-6-astra 等 3 个', today: '$3.40', month: '$96.02' };
const grok: CaseSource = { vendor: 'xai', name: 'Grok', models: 'grok-5 等 2 个', today: '$0', month: '$4.75' };
const deepseek: CaseSource = { vendor: 'deepseek', name: 'DeepSeek', models: 'deepseek-chat 等 2 个', today: '$0.21', month: '$6.30' };
const zhipu: CaseSource = { vendor: 'zhipuai', name: 'Zhipu AI', models: 'glm-5 等 2 个', today: '$0', month: '$1.08' };

/** Two keys have limits of their own, three draw on the wallet; one of the three was refused, the
 *  other two still tell the balance, so it is fresh. */
const severalKeys = (
  <RelayCase
    host="relay.example.com"
    state="余额 $128.40，约够 9 天。"
    keys={[
      {
        title: 'Claude 的密钥',
        limits: [
          { window: '5 小时', leftPct: 88, resets: '21:30' },
          { window: '每天', leftPct: 62, resets: '明天 00:00' },
        ],
        expires: '2027-03-01',
      },
      { title: 'GPT 的密钥', limits: [{ window: '每周', leftPct: 41, resets: '周二 18:00' }], expires: '不过期' },
    ]}
    sources={[claude, gpt, grok, { ...deepseek, wrong: REFUSED }, zhipu]}
    age="5 分钟前"
  />
);

// ----- A relay with one source, one key, refused three days ago -----

const gemini: CaseSource = { vendor: 'gemini', name: 'Gemini', wrong: REFUSED };

/** Today: the state line says the try failed, the old amount is a row. */
const refused = (
  <RelayCase
    host="relay-b.example.net"
    state="没查到余额，下面是 3 天前的数字。"
    old={{ amount: '$41.07', age: '3 天前' }}
    sources={[{ ...gemini, wrong: REFUSED_SHIPPED }]}
    age="3 天前"
    missed
  />
);

/** Proposed: the amount stays in the state line, in the words of the row that leads here. */
const refusedLean = <RelayCase host="relay-b.example.net" state="余额 $41.07，3 天前的数字。" sources={[gemini]} age="3 天前" missed />;

// ----- Asked directly: limits, no balance -----

const plan: CaseProvider = {
  vendor: 'zhipuai',
  name: '智谱',
  state: '每周 14% 剩余，周三 14:00 重置。',
  block: {
    title: '套餐',
    limits: [
      { window: '5 小时', leftPct: 62, resets: '18:10' },
      { window: '每周', leftPct: 14, resets: '周三 14:00' },
    ],
  },
  month: '约 $36.40（按标价估）',
  age: '5 分钟前',
};
const cap: CaseProvider = {
  vendor: 'openrouter',
  name: 'OpenRouter',
  state: '总限额 75% 剩余。',
  block: { title: '这把密钥', limits: [{ window: '总限额', leftPct: 75 }] },
  month: '约 $25.50（按标价估）',
  age: '5 分钟前',
};

export default frames([
  picture('relay-keys', '中转站，几把密钥，一把被拒', 1400, severalKeys),
  picture('relay-refused', '中转站，唯一的密钥被拒（原来）', 700, refused),
  picture('relay-refused-lean', '中转站，唯一的密钥被拒（现在）', 700, refusedLean),
  picture('direct-limits', '直连的供应商只报限额', 1300, <DirectCase providers={[plan, cap]} />),
]);
