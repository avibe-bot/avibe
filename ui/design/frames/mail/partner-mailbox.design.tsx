// Shipped frames for PartnerMailbox (`ui/src/components/workbench/letters/PartnerMailbox.tsx`),
// covering every owner-visible scene of `spec-mailbox.md` on phone (including 320px) and desktop in both themes.
import { PartnerMailbox } from '@/components/workbench/letters/PartnerMailbox';
import { MAILBOX_SCENE_FIXTURES } from '@/lib/__fixtures__/partnerMailboxServer';
import type { Bot } from '@/lib/bots';

import { frames, type FrameSpec } from '../../frame';
import { type WorkbenchFixtures } from '../../shell/fixtures';

const DESIGN_BOTS: Bot[] = [
  {
    handle: 'main',
    display_name: '助手',
    avatar: { kind: 'mascot' },
    role: '',
    agent_name: 'main',
    session_id: 'ses_main',
    builtin: true,
    hide_details: true,
  },
  {
    handle: 'product',
    display_name: '产品伙伴',
    avatar: { kind: 'emoji', emoji: '🧭', hue: 210 },
    role: '',
    agent_name: 'product',
    session_id: 'ses_product',
    builtin: false,
    hide_details: true,
  },
  {
    handle: 'scout',
    display_name: '巡检伙伴',
    avatar: { kind: 'emoji', emoji: '🐦', hue: 140 },
    role: '',
    agent_name: 'scout',
    session_id: 'ses_scout',
    builtin: false,
    hide_details: true,
  },
];

function cardWrap(bot: string) {
  return (
    <div className="min-h-full bg-background p-4">
      <div className="mx-auto max-w-xl">
        <PartnerMailbox bot={bot} />
      </div>
    </div>
  );
}

function mailFixtures(
  mailboxes: unknown,
  overrides: Partial<WorkbenchFixtures> = {},
): WorkbenchFixtures {
  return {
    letters: true,
    bots: DESIGN_BOTS,
    ...overrides,
    api: {
      '/api/session': { remote: false, letters: true },
      '/api/mail/mailboxes': mailboxes,
      '/api/mail/mailboxes/suggest?bot=main': { name: 'helper' },
      '/api/mail/mailboxes/suggest?bot=scout': { name: 'scout' },
      ...(overrides.api ?? {}),
    },
  };
}

const specs: FrameSpec[] = [
  {
    name: 'empty',
    title: '邮箱：还没有邮箱',
    width: 390,
    height: 260,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.empty),
    render: () => cardWrap('main'),
  },
  {
    name: 'load-failed',
    title: '邮箱：没读到状态（重试）',
    width: 390,
    height: 220,
    status: 'shipped',
    fixtures: mailFixtures({ available: false, reason: 'later', avibe: null, bots: [] }),
    render: () => cardWrap('main'),
  },
  {
    name: 'open-first',
    title: '开通：这台 Avibe 的第一位',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.empty),
    click: ['role=button[name="{t:letters.mailbox.empty.openAction}"]'],
    wait: 150,
    render: () => cardWrap('main'),
  },
  {
    name: 'open-next',
    title: '开通：以后的每一位',
    width: 390,
    height: 620,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    click: ['role=button[name="{t:letters.mailbox.empty.openAction}"]'],
    wait: 150,
    render: () => cardWrap('scout'),
  },
  {
    name: 'open-name-error',
    title: '开通：名字不能用',
    width: 390,
    height: 620,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    click: [
      'role=button[name="{t:letters.mailbox.empty.openAction}"]',
      { fill: 'input', text: 'helper' },
    ],
    wait: 150,
    render: () => cardWrap('scout'),
  },
  {
    name: 'open-unpaired',
    title: '开通：这台电脑还没有绑定',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.unpaired),
    click: ['role=button[name="{t:letters.mailbox.empty.openAction}"]'],
    wait: 150,
    render: () => cardWrap('main'),
  },
  {
    name: 'pair-again',
    title: '开通：需要重新绑定',
    width: 390,
    height: 720,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.pairAgain),
    click: ['role=button[name="{t:letters.mailbox.empty.openAction}"]'],
    wait: 150,
    render: () => cardWrap('main'),
  },
  {
    name: 'card',
    title: '名片：开通之后（多名字、已删可恢复）',
    width: 390,
    height: 440,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    render: () => cardWrap('product'),
  },
  {
    name: 'registering',
    title: '名片：正在开通，还没有地址',
    width: 390,
    height: 320,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.registering),
    render: () => cardWrap('main'),
  },
  {
    name: 'long-address-320',
    title: '名片：长地址（320px 宽）',
    width: 320,
    height: 540,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.longAddress),
    render: () => cardWrap('product'),
  },
  {
    name: 'card-desktop',
    title: '名片：开通之后（桌面宽度）',
    width: 768,
    height: 400,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    render: () => cardWrap('product'),
  },
  ...([['card-both', '手机', 390], ['card-both-desktop', '桌面宽度', 768]] as const).map(([name, place, width]): FrameSpec => ({
    name,
    title: `名片：普通邮箱也写得进来，长短两个地址都在（${place}）`,
    width,
    height: 400,
    status: 'shipped',
    fixtures: mailFixtures({ ...MAILBOX_SCENE_FIXTURES.firstOpened, outside: 'open', strangers: true }),
    render: () => cardWrap('main'),
  })),
  {
    name: 'open-refused',
    title: '开通：没有开通，和为什么',
    width: 390,
    height: 760,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.empty, {
      api: {
        '/api/mail/mailboxes/open': new Response(JSON.stringify({ error: 'not_registered', why: 'later' }), {
          status: 409,
          headers: { 'content-type': 'application/json' },
        }),
      },
    }),
    click: ['role=button[name="{t:letters.mailbox.empty.openAction}"]', 'role=button[name="{t:letters.mailbox.open.submit}"]'],
    wait: 300,
    render: () => cardWrap('main'),
  },
  {
    name: 'add-name',
    title: '加一个名字',
    width: 390,
    height: 660,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    click: [
      'role=button[name="{t:letters.mailbox.card.addName}"]',
      { fill: 'input >> nth=0', text: 'press' },
      { fill: 'input >> nth=1', text: '媒体联系用' },
    ],
    wait: 150,
    render: () => cardWrap('product'),
  },
  {
    name: 'add-name-error',
    title: '加一个名字：表单报错',
    width: 390,
    height: 660,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    click: [
      'role=button[name="{t:letters.mailbox.card.addName}"]',
      { fill: 'input >> nth=0', text: 'helper' },
    ],
    wait: 150,
    render: () => cardWrap('product'),
  },
  {
    name: 'name-detail',
    title: '一个名字：换掉或删掉',
    width: 390,
    height: 720,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    click: [
      'text=hiring@studio',
      'role=button[name="{t:letters.mailbox.nameDetail.deleteAction}"]',
    ],
    wait: 150,
    render: () => cardWrap('product'),
  },
  {
    name: 'close-non-last',
    title: '关掉邮箱：还有别的邮箱',
    width: 390,
    height: 540,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.multiNames),
    click: ['role=button[name="{t:letters.mailbox.card.closeMailbox}"]'],
    wait: 150,
    render: () => cardWrap('product'),
  },
  {
    name: 'close-last',
    title: '关掉邮箱：它是最后一个',
    width: 390,
    height: 620,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.firstOpened),
    click: ['role=button[name="{t:letters.mailbox.card.closeMailbox}"]'],
    wait: 150,
    render: () => cardWrap('main'),
  },
  {
    name: 'closed',
    title: '名片：关掉之后（重新开通）',
    width: 390,
    height: 260,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.closed),
    render: () => cardWrap('product'),
  },
  {
    name: 'desktop-open',
    title: '桌面弹窗：开通邮箱',
    width: 820,
    height: 760,
    status: 'shipped',
    fixtures: mailFixtures(MAILBOX_SCENE_FIXTURES.empty),
    click: ['role=button[name="{t:letters.mailbox.empty.openAction}"]'],
    wait: 150,
    render: () => cardWrap('main'),
  },
];

const designFrames = frames(specs);

export default designFrames;
