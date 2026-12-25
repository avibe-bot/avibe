// I5 · one long Turn on the Lock Screen and in the Dynamic Island (iOS Live Activity), proposed
// 2026-11-20. It follows the one running Turn of the conversation the person was viewing, and
// ends with it (Amendment 1: it starts by itself when the person leaves the App, behind the setting in
// ui/design: settings/live-activity/*; the conversation page has no entry). A card shows the Avibe mark, the session title, the Agent's display name, one of five
// states, and times; never message text, tools, files, or the instance. Title and name are written on the
// phone when tracking starts and never travel through the relay. Updates come from the instance
// through the push relay (state only); the elapsed timer counts on the phone. A card past its stale
// date stops its timer and says it may be out of date. Tapping opens that conversation, where any
// approval or question is answered as today. Contract: docs/plans/2026-11-20-ios-live-activity-contract.md.
// Kit: ui/design/kit/live-activity.tsx.
//
// A PARTNER'S CARD (proposed 2026-12-25, the frames named `partner-*`): the card follows the partner and
// says that it is at work, in its main chat as in any of its topics. No clock, no total, the partner's
// name alone; when the partner stops working the card is gone, with no 「已完成」 and no 「没有完成」.
// 等你处理, 中断了 and 已停止 stay as cards. A temporary Agent's card is unchanged: the frames above them.
import { frames } from '../../frame';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { LockScreen, Specimen, SpecimenSheet } from '../../kit/live-activity';
import { Card, Compact, Expanded, Minimal, type StateName } from './fixtures';
import { chatFixtures, chatSession, runningTurn, userSays } from '../chat/fixtures';

const bot = chatSession({ id: 'ses_cso', project_id: null, scope_id: null, title: '首席安全官', agent_name: 'cso' });
const runningChat = chatFixtures({
  session: bot,
  messages: [userSays('看一下这周新增依赖有没有高危漏洞，有问题直接开修复 PR。', 42)],
  turnState: runningTurn,
  extra: { nativeShell: { ...IOS_APP_CAPABILITIES, lockScreenProgress: 1 } },
});
const partnerChat = chatFixtures({
  session: bot,
  messages: [userSays('看一下这周新增依赖有没有高危漏洞，有问题直接开修复 PR。', 42)],
  turnState: runningTurn,
  extra: { nativeShell: { ...IOS_APP_CAPABILITIES, lockScreenProgress: 1 } },
});
const lock = (name: string, title: string, state: StateName, time?: string) => ({
  name,
  title,
  width: IPHONE_17_PRO.width,
  height: IPHONE_17_PRO.height,
  status: 'proposed' as const,
  fixtures: runningChat,
  render: () => (
    <LockScreen time={time}>
      <Card state={state} />
    </LockScreen>
  ),
});

const designFrames = frames([
  lock('lock-working', '锁屏 · 正在处理：会话标题 + Agent 名 + 计时（标题和名字在手机本地写入，计时在手机本地走）', 'working'),
  lock('lock-needs-you', '锁屏 · 等你处理：Turn 停在审批或提问上；轻点回到对话里的现有入口，锁屏上不审批', 'needsYou'),
  {
    name: 'lock-states',
    title: '锁屏卡片 · 临时 Agent · 状态对照：进行中 / 等你处理 / 已完成 / 没有完成 / 已停止 / 可能不是最新',
    width: 420,
    height: 900,
    status: 'proposed',
    fixtures: runningChat,
    render: () => (
      <SpecimenSheet>
        <Specimen label="working"><Card state="working" /></Specimen>
        <Specimen label="needsYou"><Card state="needsYou" /></Specimen>
        <Specimen label="done · ends, dismissed after 1 h"><Card state="done" /></Specimen>
        <Specimen label="failed · ends, dismissed after 1 h"><Card state="failed" /></Specimen>
        <Specimen label="stopped · ends, dismissed after 1 h"><Card state="stopped" /></Specimen>
        <Specimen label="stale · past stale date, timer stops"><Card state="stale" /></Specimen>
      </SpecimenSheet>
    ),
  },
  {
    name: 'island',
    title: '灵动岛 · 紧凑（进行中计时 / 等你处理 / 已完成 / 可能不是最新）、最小、展开',
    width: 420,
    height: 820,
    status: 'proposed',
    fixtures: runningChat,
    render: () => (
      <SpecimenSheet>
        <Specimen label="compact · working"><Compact state="working" /></Specimen>
        <Specimen label="compact · needsYou"><Compact state="needsYou" /></Specimen>
        <Specimen label="compact · done"><Compact state="done" /></Specimen>
        <Specimen label="compact · stale"><Compact state="stale" /></Specimen>
        <Specimen label="minimal · working / needsYou"><div className="flex gap-3"><Minimal state="working" /><Minimal state="needsYou" /></div></Specimen>
        <Specimen label="expanded · working"><Expanded state="working" /></Specimen>
        <Specimen label="expanded · needsYou"><Expanded state="needsYou" /></Specimen>
      </SpecimenSheet>
    ),
  },
  { ...lock('partner-lock-working', '锁屏 · 伙伴正在忙：只有伙伴的名字和这一句，没有计时', 'partnerWorking'), fixtures: partnerChat },
  {
    name: 'partner-lock-states',
    title: '锁屏卡片 · 伙伴 · 状态对照：正在忙 / 等你处理 / 中断了 / 已停止 / 可能不是最新；它停下来，卡片消失',
    width: 420,
    height: 700,
    status: 'proposed',
    fixtures: partnerChat,
    render: () => (
      <SpecimenSheet>
        <Specimen label="at work · no clock; gone when the partner stops, no last card"><Card state="partnerWorking" /></Specimen>
        <Specimen label="needsYou"><Card state="partnerNeedsYou" /></Specimen>
        <Specimen label="interrupted · stays up to 1 h; Retry is in the conversation"><Card state="partnerInterrupted" /></Specimen>
        <Specimen label="stopped · stays up to 1 h"><Card state="partnerStopped" /></Specimen>
        <Specimen label="stale · past stale date"><Card state="partnerStale" /></Specimen>
      </SpecimenSheet>
    ),
  },
  {
    name: 'partner-island',
    title: '灵动岛 · 伙伴 · 紧凑（正在忙是绿点，没有计时 / 等你处理 / 中断了）、最小、展开',
    width: 420,
    height: 640,
    status: 'proposed',
    fixtures: partnerChat,
    render: () => (
      <SpecimenSheet>
        <Specimen label="compact · at work"><Compact state="partnerWorking" /></Specimen>
        <Specimen label="compact · needsYou"><Compact state="partnerNeedsYou" /></Specimen>
        <Specimen label="compact · interrupted"><Compact state="partnerInterrupted" /></Specimen>
        <Specimen label="minimal · at work / needsYou"><div className="flex gap-3"><Minimal state="partnerWorking" /><Minimal state="partnerNeedsYou" /></div></Specimen>
        <Specimen label="expanded · at work"><Expanded state="partnerWorking" /></Specimen>
        <Specimen label="expanded · interrupted"><Expanded state="partnerInterrupted" /></Specimen>
      </SpecimenSheet>
    ),
  },
]);

export default designFrames;
