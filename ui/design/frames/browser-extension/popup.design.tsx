// The Avibe extension's popup in Chrome (#4862, second round), one frame per state, at a Chrome popup's
// width. Kit drafts: nothing here ships yet. Contract: docs/plans/device-browser-extension.md.
import { frames, type FrameSpec } from '../../frame';
import { ExtensionPopup, type PopupState } from '../../kit/browser-extension';
import { workbenchFixtures } from '../workbench/fixtures';

const WIDTH = 380;

const popup = (state: PopupState, title: string, height: number): FrameSpec => ({
  name: state,
  title,
  width: WIDTH,
  height,
  status: 'proposed',
  fixtures: workbenchFixtures(),
  render: () => <ExtensionPopup state={state} />,
});

const designFrames = frames([
  popup('signed-out', '1 · 第一次点开：登录 Avibe 账号', 380),
  popup('connect', '2 · 登录后：列出账号所在实例（完整地址和账号），一次确认全部连接', 440),
  popup('not-connected', '3 · 选了「暂不」之后：再连接的入口', 360),
  popup('idle', '4 · 已连接、没有请求：点开插件的样子；离线实例', 440),
  popup('new-instance', '5 · 账号加入了新实例：不静默连接，问一次', 600),
  popup('manage', '6 · 管理实例：逐个断开 / 连接；退出账号断开全部', 440),
  popup('request', '7 · 回应一个具体请求：实例、会话、Agent、这个标签页', 580),
  popup('cannot-hand-over', '7b · 这个标签页交不出（chrome:// 页面、商店页、开着开发者工具）', 470),
  popup('two-requests', '8 · 两个请求同时到：逐个回应，一次只交给一个会话', 600),
  popup('active', '9 · 已交出：标签组、弹出窗口、下载、剩余时间、收回', 540),
  popup('your-turn', '10 · 遇到登录 / 两步验证 / 验证码：停下交给你', 580),
  popup('ended', '11 · 结束提示（以闲置 10 分钟为例；其余原因见 records/end-reasons）', 330),
  popup('restored', '12 · 浏览器重启后：不自动接着用', 420),
  popup('blocked', '13 · 被公司管理策略屏蔽', 380),
  popup('update', '14 · 版本不匹配：扩展要更新 / 实例要更新', 500),
  popup('unsupported', '15 · Chrome 以外的浏览器', 280),
]);

export default designFrames;
