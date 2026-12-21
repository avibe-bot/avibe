// Avibe Desktop over a command-line install: the one-time ask to take over, and every state a person
// can meet after it (2026-12-21; macOS only in 3.2.15). Someone who installed Avibe by the script opens Avibe
// Desktop; the Workbench attaches as a window onto his service, and Desktop asks once whether it should
// manage Avibe from now on. The ask and what it can answer without touching anything are the Workbench's
// own dialog. From the moment the service is stopped until the built-in one serves the Workbench, the
// window shows the shell's start-up card, because the Workbench has no server then. Declined: the window
// stays a window, nothing is asked again, and the row in Settings › General is the way back in.
import { InboxPage } from '@/components/workbench/InboxPage';
import { DesktopTakeoverSettingRow } from '@/components/settings/DesktopTakeoverSetting';
import { SettingsGeneralPage } from '@/components/settings/SettingsGeneralPage';
import { BootstrapCardView } from '@/desktop/BootstrapCardView';
import type { BootstrapStatus } from '@/desktop/bootstrapView';
import type { DesktopTakeoverStatus } from '@/lib/desktopShell';

import { frames, type FrameSpec } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { inboxRow } from '../../shell/fixtures';
import { PatchedScreen } from '../../shell/PatchedScreen';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';
import { ShippedTakeoverDialog, type TakeoverDialogFrameState } from './takeover-fixtures';

const rows = [
  inboxRow('ses_cso', null, '首席安全官', 'avault 依赖里发现 2 个高危漏洞，**升级到 0.7.0** 可以修复，要我开 PR 吗？', 6, 2),
  inboxRow('ses_demo_cache', 'avibe', '修复中途断缓存', '定位到清理旧工具结果时前缀断开，PR #3141 已开，等你 review。', 12, 3),
  inboxRow('ses_pm', null, '产品经理', '需求池按优先级排好了，前三项需要你拍板。', 25, 1),
  inboxRow('ses_demo_pr', 'avibe', 'PR #3073 交付', 'CI 失败：`unit-tests (2/8)`，是 flaky 的 SQLite 锁超时，已经重跑。', 40, 2),
];
const workbench = workbenchFixtures({}, { inboxSessions: rows, unreadBySession: { ses_cso: 2, ses_demo_cache: 3, ses_pm: 1, ses_demo_pr: 2 } });
const inbox = <InboxPage onOpenSearch={() => {}} />;

/** The Workbench as the window shows it, with what stands over it. */
const over = (overlay?: React.ReactNode) => () => (
  <>
    <DesktopScreen page={inbox} />
    {overlay}
  </>
);
const dialog = (state: TakeoverDialogFrameState) => over(<ShippedTakeoverDialog state={state} />);

const card = (status: BootstrapStatus) => () => <BootstrapCardView status={status} />;
const runningCard = (code: BootstrapStatus['notice']['code']) =>
  card({ phase: 'starting', origin: '', attempt: 0, notice: { code }, retryable: false });
const unrecoveredCard = (code: BootstrapStatus['notice']['code'], retryable: boolean) =>
  card({ phase: 'failed', origin: '', attempt: 0, notice: { code }, retryable });

const general = settingsPage('general', <SettingsGeneralPage />);
/** Settings › General as Desktop shows it, with the shipped row drawn from the status the shell would
 *  answer. A design page has no bridge to the shell (the capture browser pins it absent), so the page's own
 *  reader of that status renders nothing here; the row is put where the page renders it: after the last
 *  preference panel. */
const settings = (status: DesktopTakeoverStatus) => () => (
  <PatchedScreen
    patches={[
      {
        key: 'takeover-row',
        find: (root) => [...root.querySelectorAll('section.rounded-lg')].at(-1) ?? null,
        place: 'after',
        node: <DesktopTakeoverSettingRow status={status} />,
      },
    ]}
  >
    {general()}
  </PatchedScreen>
);

const W = { width: 1200, height: 760, status: 'shipped' as const, route: '/inbox', fixtures: workbench };
const C = { width: 880, height: 600, status: 'shipped' as const };
const S = { width: 1440, height: 1140, status: 'shipped' as const, route: '/settings/general', fixtures: settingsFixtures({}, { desktopShell: true }) };
/** The Workbench the built-in Avibe now serves, saying once that the switch is done. */
const finished = { ...workbench, toasts: [{ key: 'desktopTakeover.toast.finished' as const, type: 'success' as const }] };

const designFrames: FrameSpec[] = frames([
  { ...W, name: 'ask', title: '接管 · 第一次打开：工作台已经连上（窗口模式），问一次。两段正文，一行小字说明「暂不切换」，两个按钮；没有 ×，只有这两个出口', render: dialog('ask') },
  { ...W, name: 'ask-checking', title: '接管 · 按下「切换到桌面端管理」：还没动任何东西，正在检查。按钮自己转圈，两个都不可按，弹窗不可关，什么都不挪动', render: dialog('checking') },
  { ...W, name: 'ask-refused', title: '接管 · 检查后不能切换（数据版本更高）：没有改动任何内容，一句话，一个「关闭」', render: dialog('refused') },
  { ...C, name: 'running-stopping', title: '接管 · 进行中 · 壳自己的卡片：正在停止命令行版 Avibe（工作台此时没有服务，画不了）', render: runningCard('takeover_stopping') },
  { ...C, name: 'running-starting', title: '接管 · 进行中：正在启动 Avibe', render: runningCard('takeover_starting') },
  { ...C, name: 'running-cli', title: '接管 · 进行中：正在更新终端里的 vibe 命令', render: runningCard('takeover_updating_cli') },
  { ...C, name: 'rolling-back', title: '接管 · 没能完成，引擎自己在恢复：正在恢复命令行版 Avibe', render: runningCard('takeover_rolling_back') },
  { ...W, name: 'finished', title: '接管 · 完成：壳自己打开工作台（现在由内置的 Avibe 提供），一条提示，不用再点什么', fixtures: finished, render: over() },
  { ...W, name: 'failed-restored', title: '接管 · 没能完成、已恢复：工作台回来了（还是命令行版），一句话，一个「关闭」；以后从设置再试', render: dialog('failed') },
  { ...C, name: 'unrecovered', title: '接管 · 没能完成、也没能恢复（少见），命令行版的启动器还在：壳的卡片，先说要做什么，再说发生了什么；「重试」', render: unrecoveredCard('takeover_unrecovered_cli', true) },
  { ...C, name: 'unrecovered-desktop', title: '接管 · 没能完成、也没能恢复，而桌面端自己的 Avibe 或它的 vibe 命令已经换上：终端里的 vibe start 帮不上，所以说另一句真话：退出桌面端再打开。没有「重试」（它接不上任何东西）', render: unrecoveredCard('takeover_unrecovered_desktop', false) },
  { ...C, name: 'unrecovered-reinstall', title: '接管 · 没能完成、也没能恢复，而桌面端的 vibe 命令已经换上、命令行版按原样起不来：先重新安装，再 vibe start，再「重试」，每一步都写出来。那一行安装命令就在卡片上（可以选中复制，和安装文档里的是同一行）', render: unrecoveredCard('takeover_unrecovered_reinstall', true) },
  { ...C, name: 'recovering', title: '启动 · 上次切换没做完：壳先恢复，说的是这件事，不用泛泛的「正在准备」；不写时长（通常几秒，最坏几分钟，都保证不了）', render: runningCard('takeover_recovering') },
  { ...W, name: 'declined', title: '接管 · 暂不切换之后：就是工作台，窗口模式，不再问，哪里都不留提示', render: over() },
  {
    ...S,
    name: 'settings-offer',
    title: '设置 › 常规 · 连着命令行版 Avibe：这一行是以后再切换的入口，按下打开同一个弹窗',
    render: settings({ eligible: true, should_prompt: false, in_progress: false, managed_by_desktop: false }),
  },
  {
    ...S,
    name: 'settings-refused',
    title: '设置 › 常规 · 现在不能切换（桌面应用比命令行版旧）：按钮不可按，旁边一句为什么',
    render: settings({ eligible: true, should_prompt: false, in_progress: false, managed_by_desktop: false, refusal_code: 'newer_runtime' }),
  },
  {
    ...S,
    name: 'settings-managed',
    title: '设置 › 常规 · 已由桌面端管理：同一行变成状态，没有按钮，也没有回去的开关',
    render: settings({ eligible: false, should_prompt: false, in_progress: false, managed_by_desktop: true }),
  },
]);

export default designFrames;
