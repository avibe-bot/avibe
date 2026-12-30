// Scene components for `contacts.design.tsx` (kept in a separate module so the frame file
// exports only `default designFrames` and satisfies `react-refresh/only-export-components`).
import { useTranslation } from 'react-i18next';

import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { ContactsPageView } from '@/components/workbench/contacts/ContactsPageView';
import { PartnerCardView } from '@/components/workbench/contacts/PartnerCardView';
import { CardWaitRow } from '@/components/workbench/waits/CardWaitRow';
import {
  buildPartnerListRows,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
} from '@/components/workbench/contacts/contactsModel';
import type { BotCard, BotCardWait, HarnessWaitsCounts } from '@/lib/apiClient/types';
import type { Bot, BotMatter } from '@/lib/bots';
import type { TopicRowData } from '@/lib/topicList/types';

import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, session } from '../../shell/fixtures';

const HOUR_MS = 60 * 60_000;
const DAY_MS = 24 * HOUR_MS;
const ago = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();

/** One open topic with a partner, as `/api/topic-list/page?partner=` answers it. */
function partnerTopic(partner: string, id: string, title: string, said: string | null, agoMs: number, mine = false): TopicRowData {
  const iso = ago(agoMs);
  return {
    ...session(id, '', title, {
      scope_id: `avibe::topic::${id}`,
      project_id: null,
      agent_id: null,
      agent_name: null,
      agent_backend: null,
      agent_variant: null,
      model: null,
      reasoning_effort: null,
      visibility: 'topic',
      updated_at: iso,
      last_active_at: iso,
    }),
    partner,
    sentence: said === null ? null : { text: said, message_id: `msg_${id}`, at: iso, ...(mine ? { speaker: { kind: 'you' as const } } : {}) },
    sorted_at: iso,
    capabilities: { can_chat: true, can_move: true, can_edit: true },
  };
}

function useCast() {
  const { t, i18n } = useTranslation();
  const en = i18n.language.startsWith('en');
  const pick = <T,>(zh: T, english: T): T => (en ? english : zh);

  const main: Bot = {
    ...bot('main', '', pick('你的第一联系人：商量、分派、跟进', 'Your first point of contact'), { kind: 'mascot' }),
    line: pick('整理本周发布清单与回归记录，待桌面端签字后合并。', 'Tracking this week’s release checklist and sign-off notes.'),
    line_set_at: ago(5 * DAY_MS),
    last_turn_failed: false,
  };
  const inHand: BotMatter[] = [
    { name: pick('rc47 发布', 'rc47 release'), line: pick('已冻结，等签名；傍晚前装到你的 Mac', 'Frozen, waiting to be signed; on your Mac before evening'), set_at: ago(4 * 60_000) },
    { name: pick('四平台更新说明', 'Notes for four platforms'), line: pick('中文写完，英文校对中', 'Chinese is done, English is being proofread'), set_at: ago(48 * 60_000) },
    { name: pick('安装包校验值', 'Installer checksums'), line: pick('Windows 那份对不上，正在重打，打完再核一遍四个平台的大小和签名', 'The Windows one does not match; it is being built again, then all four are checked once more'), set_at: ago(4 * HOUR_MS) },
    { name: pick('下周的发布日历', 'Next week’s calendar'), line: pick('等测试机空出来', 'Waits for the test machine'), set_at: ago(9 * HOUR_MS) },
    { name: pick('苹果审核', 'App Store review'), line: '', set_at: ago(20 * HOUR_MS) },
    { name: pick('旧版本下架', 'Retiring old versions'), line: pick('一月再说', 'Not before January'), set_at: ago(3 * DAY_MS) },
    { name: pick('更新失败的统计', 'Failed updates, counted'), line: pick('等一周的数', 'Waits for a week of numbers'), set_at: ago(5 * DAY_MS) },
  ];
  const release: Bot = {
    ...bot('release', pick('发布负责人', 'Release lead'), pick('版本发布与验收', 'Releases and sign-off'), { kind: 'emoji', emoji: '🚀', hue: 262 }),
    line: inHand.map((matter) => matter.name).join(' · '),
    line_set_at: inHand[0].set_at,
    matters: inHand,
    last_turn_failed: false,
  };
  const security: Bot = {
    ...bot('cso', pick('首席安全官', 'Security lead'), pick('依赖与权限的安全审计，每周汇报', 'Security audits, a report every week'), { kind: 'emoji', emoji: '🛡️', hue: 200 }),
    line: pick(
      '本轮依赖扫描已完成，未发现高危项；下周一例行复核密钥权限边界。',
      'Dependency scan finished with no high-risk items; key boundaries due Monday.',
    ),
    line_set_at: ago(2 * HOUR_MS),
    last_turn_failed: false,
  };
  const pm: Bot = {
    ...bot('pm', pick('产品经理', 'Product manager'), pick('需求池整理与优先级', 'Keeps the backlog in order'), { kind: 'emoji', emoji: '🧭', hue: 42 }),
    line: null,
    line_set_at: null,
    last_turn_failed: false,
  };

  return { t, en, pick, main, release, security, pm };
}

export function BookScene({ mode }: { mode: 'book' | 'first-day' | 'rows' }) {
  const { t, pick, main, release, security, pm } = useCast();
  const partners: Bot[] =
    mode === 'first-day'
      ? [
          { ...main, line: null, line_set_at: null },
          { ...release, line: null, line_set_at: null },
          { ...security, line: null, line_set_at: null },
          { ...pm, line: null, line_set_at: null },
        ]
      : mode === 'rows'
        ? [
            release,
            main,
            pm,
            {
              ...bot('notes', pick('记录员', 'Notetaker'), '', { kind: 'emoji', emoji: '🖋️', hue: 150 }),
              line: null,
              line_set_at: null,
            },
            {
              ...security,
              last_turn_failed: true,
              last_turn_error: {
                text: pick('依赖扫描超时，未完成检查。', 'Dependency scan timed out before finishing.'),
                at: ago(12 * 60_000),
              },
            },
          ]
        : [main, release, security, pm];

  const counts: HarnessWaitsCounts =
    mode === 'book'
      ? { waiting: 274, problem: 2 }
      : mode === 'first-day'
        ? { waiting: 0, problem: 0 }
        : { waiting: 18, problem: 0 };

  return (
    <ContactsPageView
      topStrip={<CapabilityTabs />}
      partners={buildPartnerListRows(partners, t, DESIGN_NOW)}
      waitsRow={resolveWaitsRowSummary(counts, true, t)}
      selectedHandle={null}
      detailOpen={false}
    />
  );
}

function samplePartnerTopics(handle: string, pick: <T,>(zh: T, en: T) => T) {
  return {
    rows: [
      partnerTopic(handle, 'top0000000001', pick('3.3 的发版清单', 'Release list for 3.3'), pick('校验值对过了，四个平台都一致。', 'Checksums match on all four platforms.'), 12 * 60_000),
      partnerTopic(handle, 'top0000000002', pick('Windows 安装包的签名', 'Signing the Windows installer'), pick('证书下周到期，先续上。', 'The certificate expires next week, renew it first.'), 3 * HOUR_MS, true),
      partnerTopic(handle, 'top0000000003', pick('回滚演练', 'Rollback drill'), null, 2 * DAY_MS),
    ],
    unreadOf: (id: string) => (id === 'top0000000001' ? 2 : 0),
    hasMore: true,
    loadingMore: false,
    error: false,
    onLoadMore: () => undefined,
    onRetry: () => undefined,
  };
}

function sampleWaits(pick: <T,>(zh: T, english: T) => T): Pick<BotCard, 'next' | 'waits' | 'wait_count'> {
  const wait = (kind: 'task' | 'watch', id: string, name: string, next: number | null): BotCardWait => ({
    kind, id, name, owner: null, lifecycle_state: 'waiting', health: 'healthy', consecutive_failures: 0, problem: false,
    next_run_at: next === null ? null : ago(-next), waiting_since: ago(3 * HOUR_MS), finished_at: null, runtime: null,
  });
  return {
    next: [
      {
        name: pick('更新说明的最后一句', 'The last sentence of the notes'),
        message: pick('他选了哪句就写进四个平台的说明，再请首席安全官看一眼「权限」那段。', 'Put the one he chose into all four notes, then have the paragraph on permissions read once more.'),
        answer: { session_id: 'top_demo', message_id: 'msg_demo' },
      },
      {
        name: pick('签名好了就上传', 'Upload once it is signed'),
        message: pick('签名好了就上传，核对四个平台的大小，然后告诉他可以装了。', 'Upload it, compare the four sizes, then tell him it can be installed.'),
        of: pick('安装包签名', 'installer signing'),
        who: { handle: 'cso', display_name: pick('首席安全官', 'Security lead') },
      },
    ],
    waits: [
      wait('task', 'task_1', pick('每天早上看一遍昨天的回归', 'Yesterday’s regressions, every morning'), 20 * HOUR_MS),
      wait('watch', 'watch_1', pick('苹果审核有没有结果', 'A word from App Store review'), null),
    ],
    wait_count: 6,
  };
}

export function PartnerCardScene({
  failed = false,
  topicsError = false,
  waiting = false,
}: {
  failed?: boolean;
  topicsError?: boolean;
  waiting?: boolean;
}) {
  const { t, pick, release, security } = useCast();
  const subject = failed
    ? {
        ...security,
        last_turn_failed: true,
        last_turn_error: {
          text: pick('依赖扫描超时，模型请求在第 3 步中断。', 'Dependency scan timed out at step 3.'),
          at: ago(12 * 60_000),
        },
      }
    : release;
  const card: BotCard = {
    handle: subject.handle,
    session_id: subject.session_id,
    when: null,
    line: subject.line,
    line_set_at: subject.line_set_at,
    ...(subject.matters ? { matters: subject.matters } : {}),
    last_turn_failed: subject.last_turn_failed,
    last_turn_error: subject.last_turn_error ?? null,
    ...(waiting ? sampleWaits(pick) : { waits: [], wait_count: 0 }),
    running_count: failed ? 0 : 4,
    directory: `/Users/demo/.avibe/bots/${subject.handle}`,
  };
  const model = resolvePartnerCardModel({
    partner: subject,
    card,
    canEditSettings: true,
    canReadWaits: true,
    canReadRunning: true,
    t,
    now: DESIGN_NOW,
  });
  return (
    <ContactsPageView
      partners={[]}
      waitsRow={null}
      selectedHandle={subject.handle}
      detailOpen
      detail={
        <PartnerCardView
          model={model}
          onBack={() => undefined}
          onOpenAllLetters={() => undefined}
          newTopicHref="/chat"
          renderWaitRow={(wait) => <CardWaitRow wait={wait} />}
          topics={
            failed || waiting
              ? null
              : topicsError
                ? {
                    rows: [],
                    unreadOf: () => 0,
                    hasMore: false,
                    loadingMore: false,
                    error: true,
                    onLoadMore: () => undefined,
                    onRetry: () => undefined,
                  }
                : samplePartnerTopics(subject.handle, pick)
          }
        />
      }
    />
  );
}

export function DesktopContactsScene({ opened = true }: { opened?: boolean }) {
  const { t, pick, main, release, security, pm } = useCast();
  const partners = [main, release, security, pm];
  const counts: HarnessWaitsCounts = { waiting: 274, problem: 2 };
  const card: BotCard = {
    handle: release.handle,
    session_id: release.session_id,
    when: null,
    line: release.line,
    line_set_at: release.line_set_at,
    last_turn_failed: release.last_turn_failed,
    last_turn_error: release.last_turn_error ?? null,
    waits: [],
    wait_count: 0,
    running_count: 4,
    directory: '/Users/demo/.avibe/bots/release',
  };
  const model = resolvePartnerCardModel({
    partner: release,
    card,
    canEditSettings: true,
    canReadWaits: true,
    canReadRunning: true,
    t,
    now: DESIGN_NOW,
  });

  return (
    <DesktopScreen
      page={
        <ContactsPageView
          partners={buildPartnerListRows(partners, t, DESIGN_NOW)}
          waitsRow={resolveWaitsRowSummary(counts, true, t)}
          selectedHandle={opened ? release.handle : null}
          detailOpen={opened}
          detail={
            opened ? (
              <PartnerCardView
                model={model}
                newTopicHref="/chat"
                topics={samplePartnerTopics(release.handle, pick)}
              />
            ) : null
          }
        />
      }
    />
  );
}
