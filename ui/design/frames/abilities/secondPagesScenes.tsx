// Scenes for `second-pages.design.tsx`: 通讯录 with a partner's card open, in the shape of a busy install
// (a partner whose own line is nine days old, three waits of six on the card, two Sessions running), and
// 定时和等待 opened from that card. Shipped views only, on the design cast.
import { useTranslation } from 'react-i18next';

import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { ContactsPageView } from '@/components/workbench/contacts/ContactsPageView';
import { PartnerCardView } from '@/components/workbench/contacts/PartnerCardView';
import { buildPartnerListRows, resolvePartnerCardModel, resolveWaitsRowSummary } from '@/components/workbench/contacts/contactsModel';
import { CardWaitRow } from '@/components/workbench/waits/CardWaitRow';
import type { BotCard, BotCardWait, HarnessWaitsCounts } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';

import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot } from '../../shell/fixtures';

const HOUR_MS = 60 * 60_000;
const DAY_MS = 24 * HOUR_MS;
const ago = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();
const ahead = (ms: number) => new Date(DESIGN_NOW + ms).toISOString();

/** Four partners: the main one wrote its line nine days ago, one two days ago, two today. */
function cast(): Bot[] {
  return [
    {
      ...bot('main', '', '你的第一联系人：和你商量，替你分派和跟进', { kind: 'mascot' }),
      line: '主会话：3.2.14 已上线收口；待周四 04:30 清理旧安装包、13:00 改名走查',
      line_set_at: ago(9 * DAY_MS),
      last_turn_failed: false,
    },
    {
      ...bot('pm', '产品经理', '需求池整理与优先级', { kind: 'emoji', emoji: '🧭', hue: 42 }),
      line: 'Three lines side by side: topics, the two new entries, the mailbox',
      line_set_at: ago(2 * DAY_MS),
      last_turn_failed: false,
    },
    {
      ...bot('cso', '首席安全官', '依赖与权限的安全审计，每周汇报', { kind: 'emoji', emoji: '🛡️', hue: 200 }),
      line: '完成磁盘占用 12GB 的根因取证（不是 Avibe 的监听），报告在话题里',
      line_set_at: ago(3 * HOUR_MS),
      last_turn_failed: false,
    },
    {
      ...bot('release', '发布负责人', '版本发布与验收', { kind: 'emoji', emoji: '🚀', hue: 262 }),
      line: '完成周日 10:00 复盘：周末不开新版本，候选版留到周一',
      line_set_at: ago(5 * HOUR_MS),
      last_turn_failed: false,
    },
  ];
}

const wait = (id: string, name: string, inMs: number): BotCardWait => ({
  kind: 'task',
  id,
  name,
  owner: null,
  lifecycle_state: 'waiting',
  health: 'healthy',
  consecutive_failures: 0,
  problem: false,
  next_run_at: ahead(inMs),
  waiting_since: null,
  finished_at: null,
  runtime: null,
});

function useBook() {
  const { t } = useTranslation();
  const partners = cast();
  const main = partners[0];
  const card: BotCard = {
    handle: main.handle,
    session_id: main.session_id,
    when: null,
    line: main.line,
    line_set_at: main.line_set_at,
    last_turn_failed: false,
    last_turn_error: null,
    waits: [
      wait('tsk_pipeline', '公开版本对不上发布流水线就报警', 1 * 60_000),
      wait('tsk_disclosure', 'Crypto disclosure watch', 76 * 60_000),
      wait('tsk_logs', '浏览器日志封顶 200MB', 9.5 * HOUR_MS),
    ],
    wait_count: 6,
    running_count: 2,
    directory: '/Users/demo/.avibe/bots/main',
  };
  const model = resolvePartnerCardModel({ partner: main, card, canEditSettings: true, canReadWaits: true, canReadRunning: true, t, now: DESIGN_NOW });
  const counts: HarnessWaitsCounts = { waiting: 166, problem: 3 };
  return {
    main,
    model,
    rows: buildPartnerListRows(partners, t, DESIGN_NOW),
    waitsRow: resolveWaitsRowSummary(counts, true, t),
  };
}

/** 通讯录 on the desktop, the main partner's card open. `screen`: with the sidebar, as the window shows it. */
export function ContactsDeskScene({ screen = true }: { screen?: boolean }) {
  const { main, model, rows, waitsRow } = useBook();
  const page = (
    <ContactsPageView
      partners={rows}
      waitsRow={waitsRow}
      selectedHandle={main.handle}
      detailOpen
      detail={<PartnerCardView model={model} renderWaitRow={(each) => <CardWaitRow wait={each} />} />}
    />
  );
  return screen ? <DesktopScreen page={page} /> : page;
}

/** 通讯录 on a phone: the list, or the main partner's card as its own screen. */
export function ContactsPhoneScene({ card = false }: { card?: boolean }) {
  const { main, model, rows, waitsRow } = useBook();
  return (
    <ContactsPageView
      topStrip={<CapabilityTabs />}
      partners={rows}
      waitsRow={waitsRow}
      selectedHandle={card ? main.handle : null}
      detailOpen={card}
      detail={card ? <PartnerCardView model={model} onBack={() => undefined} renderWaitRow={(each) => <CardWaitRow wait={each} />} /> : null}
    />
  );
}
