// Scene components for `contacts.design.tsx` (kept in a separate module so the frame file
// exports only `default designFrames` and satisfies `react-refresh/only-export-components`).
import { useTranslation } from 'react-i18next';

import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { ContactsPageView } from '@/components/workbench/contacts/ContactsPageView';
import { PartnerCardView } from '@/components/workbench/contacts/PartnerCardView';
import {
  buildPartnerListRows,
  resolveContactsHeaderState,
  resolvePartnerCardModel,
  resolveWaitsRowSummary,
} from '@/components/workbench/contacts/contactsModel';
import type { BotCard, HarnessWaitsCounts } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';

import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot } from '../../shell/fixtures';

const HOUR_MS = 60 * 60_000;
const DAY_MS = 24 * HOUR_MS;
const ago = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();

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
  const release: Bot = {
    ...bot('release', pick('发布负责人', 'Release lead'), pick('版本发布与验收', 'Releases and sign-off'), { kind: 'emoji', emoji: '🚀', hue: 262 }),
    line: pick(
      '正在核对候选版安装包校验值与四平台说明，通过后推送给测试环境。',
      'Verifying candidate installer checksums and platform notes before pushing to test.',
    ),
    line_set_at: ago(4 * HOUR_MS),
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
      headerState={resolveContactsHeaderState(counts, true, t)}
      partners={buildPartnerListRows(partners, t, DESIGN_NOW)}
      waitsRow={resolveWaitsRowSummary(counts, true, t)}
      selectedHandle={null}
      detailOpen={false}
    />
  );
}

export function PartnerCardScene({ failed = false }: { failed?: boolean }) {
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
    last_turn_failed: subject.last_turn_failed,
    last_turn_error: subject.last_turn_error ?? null,
    waits: [],
    wait_count: 0,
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
      detail={<PartnerCardView model={model} onBack={() => undefined} />}
    />
  );
}

export function DesktopContactsScene({ opened = true }: { opened?: boolean }) {
  const { t, main, release, security, pm } = useCast();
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
          headerState={resolveContactsHeaderState(counts, true, t)}
          partners={buildPartnerListRows(partners, t, DESIGN_NOW)}
          waitsRow={resolveWaitsRowSummary(counts, true, t)}
          selectedHandle={opened ? release.handle : null}
          detailOpen={opened}
          detail={opened ? <PartnerCardView model={model} /> : null}
        />
      }
    />
  );
}
