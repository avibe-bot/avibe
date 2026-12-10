// The Avibe extension's popup in Chrome (#4862, second round), one frame per state, at a Chrome popup's
// width. Kit drafts: nothing here ships yet. Contract: docs/plans/device-browser-extension.md.
import { frames, type FrameSpec } from '../../frame';
import { ExtensionPopup, type PopupState } from '../../kit/browser-extension';
import { REQUEST_MAX, REQUEST_ORG, type TabRequest } from '../../kit/browser-extension-data';
import { workbenchFixtures } from '../workbench/fixtures';

const WIDTH = 380;

type Data = { name?: string; active?: TabRequest; pending?: TabRequest[] };

const popup = (state: PopupState, title: string, height: number, data: Data = {}): FrameSpec => ({
  name: data.name ?? state,
  title,
  width: WIDTH,
  height,
  status: 'proposed',
  fixtures: workbenchFixtures(),
  render: () => <ExtensionPopup state={state} active={data.active} pending={data.pending} />,
});

const designFrames = frames([
  popup('signed-out', '1 · 第一次点开：登录 Avibe 账号', 380),
  popup('connect', '2 · 登录后：列出账号所在实例（完整地址和账号），一次确认全部连接', 440),
  popup('connect-result', '2b · 部分连上：逐个实例显示结果；身份校验没通过的不降级，可重试', 470),
  popup('not-connected', '3 · 选了「暂不」之后：再连接的入口', 360),
  popup('idle', '4 · 已连接、没有请求：点开插件的样子；离线实例', 440),
  popup('new-instance', '5 · 账号加入了新实例：不静默连接，问一次', 600),
  popup('manage', '6 · 管理实例：逐个断开 / 连接；换账号；退出账号断开全部', 500),
  popup('manage-in-use', '6b · 管理实例：标出正在使用浏览器的实例，断开它会先收回', 600),
  popup('switch-account', '6c · 换账号：先退出旧账号，删除它的全部连接', 360),
  popup('request', '7 · 回应一个具体请求：实例、会话、Agent、有效期、这个标签页、Agent 能做什么', 620),
  popup('cannot-hand-over', '7b · 这个标签页交不出（chrome:// 页面、商店页、开着开发者工具）', 470),
  popup('request-gone', '7c · 点之前请求已取消或过期：什么也没交出', 430),
  popup('two-requests', '8 · 两个请求同时到：逐个回应，一次只交给一个会话', 600),
  popup('active-waiting', '8b · 交给 CoinSummer 后：显示实际交给的实例 / 会话 / Agent；另一个请求可拒绝、不能交出', 760, { active: REQUEST_ORG, pending: [REQUEST_MAX] }),
  popup('active', '9 · 已交出：标签组、弹出窗口、下载、剩余时间、收回', 560),
  popup('active-ending', '9b · 【B 占位 #4】快到时限：就地提醒 1 分钟，不弹通知，60 分钟不延长', 580),
  popup('remote-active', '9c · 远程交出中（2026-12-10 15:09 新增）：标「远程交出 · 来自 iPhone」，只用 Agent 新开的标签组，不限时', 540),
  popup('your-turn', '10 · 遇到登录 / 两步验证 / 验证码：停下交给你；【B 占位 #10】只给回会话入口', 620),
  popup('ended', '11 · 结束提示：原因说一次，点「完成」回到还在等的请求', 420, { active: REQUEST_ORG, pending: [REQUEST_MAX] }),
  popup('restored', '12 · 浏览器重启后：不自动接着用', 420),
  popup('blocked', '13 · 被公司管理策略屏蔽', 380),
  popup('update', '14 · 版本不匹配：扩展要更新 / 实例要更新', 500),
  popup('unsupported', '15 · Chrome 以外的浏览器', 280),
]);

export default designFrames;
