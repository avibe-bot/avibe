// The Avibe extension's popup in Chrome (#4862, second round), one frame per state, at a Chrome popup's
// width. Kit drafts: nothing here ships yet. Contract: docs/plans/device-browser-extension.md.
import { frames, type FrameSpec } from '../../frame';
import { BrowserKeyChangePopup, BrowserWaitsPopup, ExtensionPopup, ToolbarIcon, type PopupState } from '../../kit/browser-extension';
import { REQUEST_MAX, REQUEST_ORG, type TabRequest } from '../../kit/browser-extension-data';
import { workbenchFixtures } from '../workbench/fixtures';

const WIDTH = 380;

type Data = { name?: string; active?: TabRequest; pending?: TabRequest[]; direct?: boolean; partial?: boolean; reveal?: string; confirming?: boolean; accountMenu?: boolean };

const popup = (state: PopupState, title: string, height: number, data: Data = {}): FrameSpec => ({
  name: data.name ?? state,
  title,
  width: WIDTH,
  height,
  status: 'proposed',
  fixtures: workbenchFixtures(),
  render: () => <ExtensionPopup state={state} active={data.active} pending={data.pending} direct={data.direct} partial={data.partial} reveal={data.reveal} confirming={data.confirming} accountMenu={data.accountMenu} />,
});

const designFrames = frames([
  popup('signed-out', '1 · 从会话卡片装好扩展后第一次点开：登录 Avibe 账号', 380),
  popup('connect', '2 · 登录后：列出账号所在实例（完整地址和账号），前面勾选、默认全选；「连接所选（N）」或「暂不」', 420),
  popup('connect-result', '2b · 部分连上：逐个实例显示结果；身份校验没通过的不降级，可重试；「完成」关掉弹窗', 520),
  popup('idle', '2c · 之后再点开：显示当前状态，Max 已连接、CoinSummer 没连上（可重试）', 560, { name: 'idle-partial', partial: true }),
  { name: 'key-change-review', title: 'Review a changed instance key', width: WIDTH, height: 470,
    status: 'proposed', fixtures: workbenchFixtures(), render: () => <BrowserKeyChangePopup expanded={false} /> },
  { name: 'key-change-confirm', title: 'Confirm before reconnecting to the instance', width: WIDTH, height: 470,
    status: 'proposed', fixtures: workbenchFixtures(), render: () => <BrowserKeyChangePopup expanded /> },
  { name: 'new-device-waits', title: '2d · 开着「新设备需要我确认」的实例：等确认，确认后自动连上', width: WIDTH, height: 330,
    status: 'proposed', fixtures: workbenchFixtures(), render: () => <BrowserWaitsPopup /> },
  { name: 'link-ended', title: '2e · 实例那边拒绝了它，或者让它退出了：重新连接', width: WIDTH, height: 330,
    status: 'proposed', fixtures: workbenchFixtures(), render: () => <BrowserWaitsPopup ended /> },
  popup('not-connected', '3 · 选了「暂不」之后：再连接的入口', 360),
  popup('idle', '4 · 已连接、没有请求：点开插件的样子；「免确认使用这个浏览器」开关（默认关）；离线实例', 560),
  popup('direct-confirm', '4b · 打开免确认：一屏读完的 3 条（登录身份与网页误导；付款 / 改密码 / 两步验证停下等你，发送删除先问；随时可关）', 480),
  popup('idle', '4c · 免确认已打开、没有 Agent 在用', 560, { name: 'idle-direct-on', direct: true }),
  popup('direct-active', '4d · 免确认使用中：Agent 正在使用 · 来自哪个实例 / 会话，停止并收回，开关就在下面', 720),
  popup('new-instance', '5 · 账号加入了新实例：不静默连接，问一次', 600),
  popup('idle', '6 · 断开一个实例：主页每个已连接的实例，悬停（触屏常显、键盘焦点可达）时出现「断开」，其他实例不受影响', 560, { name: 'instance-disconnect', reveal: 'max' }),
  popup('active', '6b · 断开正在使用浏览器的实例：标出它，断开前一句说明「断开会同时收回浏览器」', 830, { name: 'disconnect-in-use', reveal: 'max', confirming: true }),
  popup('idle', '6c · 点右上角的账号：「切换账号」「退出并断开全部」', 560, { name: 'account-menu', accountMenu: true }),
  popup('switch-account', '6d · 切换账号：先退出旧账号，删除它的全部连接', 360),
  popup('request', '7 · 回应一个具体请求：实例、会话、Agent、有效期、这个标签页、Agent 能做什么', 720),
  popup('cannot-hand-over', '7b · 这个标签页交不出（chrome:// 页面、商店页、开着开发者工具）', 470),
  popup('request-gone', '7c · 点之前请求已取消或过期：什么也没交出', 430),
  popup('two-requests', '8 · 两个请求同时到：逐个回应，一次只交给一个会话', 600),
  popup('active-waiting', '8b · 交给 CoinSummer 后：显示实际交给的实例 / 会话 / Agent；另一个请求可拒绝、不能交出', 990, { active: REQUEST_ORG, pending: [REQUEST_MAX] }),
  popup('active', '9 · 已交出：交给 Agent 的标签页、弹出窗口、下载、不限时、收回', 750),
  popup('your-turn', '10 · 遇到登录 / 两步验证 / 验证码：停下交给你；只给回会话入口', 900),
  popup('ended', '11 · 结束提示：原因说一次；「完成」关掉弹窗，还在等的请求下次点开再回应', 420, { active: REQUEST_ORG, pending: [REQUEST_MAX] }),
  popup('restored', '12 · 浏览器重启后：不自动接着用', 420),
  popup('blocked', '13 · 被公司管理策略屏蔽', 380),
  popup('update', '14 · 版本不匹配：扩展要更新 / 实例要更新', 500),
  popup('unsupported', '15 · Chrome 以外的浏览器', 280),
  {
    name: 'toolbar-dot',
    title: '16 · 工具栏图标：有可以回应的请求时只亮一个点，不显示数量、实例或会话，不发系统通知',
    width: WIDTH,
    height: 150,
    status: 'proposed',
    fixtures: workbenchFixtures(),
    render: () => <div className="flex flex-col gap-3 p-4"><ToolbarIcon dot={false} /><ToolbarIcon dot /></div>,
  },
]);

export default designFrames;
