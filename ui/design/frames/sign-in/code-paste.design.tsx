import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { frames, type FrameSpec } from '../../frame';
import {
  CodeEntryDraft,
  EnrollCodeDraft,
  OnDesktop,
  OnPhone,
  SystemKeyboard,
  TotpDraft,
} from '../../kit/sign-in-otp';
import { copyFor } from '../desktop/instances-fixtures';
import { account, bilingual, longEmail } from '../mobile-app/fixtures';

/**
 * Getting the 6-digit code in without retyping it (Max, 2026-12-01). He is comparing two shapes —
 * a resting button he presses, and the code arriving by itself — and has not picked one, so this
 * file draws both and the states each one really has. None of these is "the proposal".
 *
 * One field serves macOS, Windows and iPhone: the shared flow's `OtpCells`
 * (`src/sign-in/screens.tsx`), drawn by the App's React UI on every platform, including inside the
 * iPhone App's WKWebView. So this is one drawing, not three — but what can be *built* behind it
 * differs per platform, and that is the matrix in
 * `docs/plans/2026-12-01-code-paste-and-code-email.md`. Read it before reading these as options:
 * the `A-*` frames need no native work, the `B-*` frames need the native layer to notice a copied
 * code (new on every platform, impossible in a browser), and `C-*` is only reachable on macOS and
 * Windows.
 *
 * Nothing here changes the step's own rules: the hint, the footer, the primary action, the resend,
 * the 6-digit limit, and when a completed code is submitted all stay as they ship. The hidden
 * `autocomplete="one-time-code"` input stays too, so the system keyboard's suggestion bar and the
 * platform's own code autofill keep whatever behaviour they have today.
 *
 * Today's shipped states are already drawn: `mobile-app/welcome/code-*` (phone),
 * `desktop/sign-in/code` (account window), `desktop/instances/enroll-*` (authenticator setup).
 *
 * Sample codes are `123456`, the digits the shipped frames already use. No frame shows real
 * clipboard contents.
 *
 * avibe.bot's website signs in through a different field in a different repository (one
 * letter-spaced input); its frames are `web-sign-in/code-paste/*` there.
 */

const CODE = '123456';
const DESKTOP: [number, number] = [1200, 800];
const SESSION = { '/api/session': { remote: true, authenticated: true, email: account.email } };

type DeskOptions = { size?: [number, number]; status?: FrameSpec['status'] };

/** A desktop frame in both languages, as `desktop/sign-in` draws the account window's steps. */
const desk = (
  name: string,
  title: string,
  render: () => React.ReactNode,
  { size = DESKTOP, status = 'proposed' }: DeskOptions = {},
): FrameSpec[] => (['zh', 'en'] as const).map((lang) => ({
  name: `${name}-${lang}`,
  title: `${title} · ${lang === 'zh' ? '中文' : 'English'}`,
  width: size[0],
  height: size[1],
  themes: ['light', 'dark'],
  status,
  fixtures: { bots: [], api: SESSION, copy: copyFor(lang === 'en' ? en : zh) },
  render: () => <OnDesktop>{render()}</OnDesktop>,
}));

/** A comparison frame drawn in Chinese only: it settles a layout question, not a wording one. */
const compare = (name: string, title: string, size: [number, number], render: () => React.ReactNode): FrameSpec => ({
  name,
  title,
  width: size[0],
  height: size[1],
  themes: ['light', 'dark'],
  status: 'proposed',
  fixtures: { bots: [], api: SESSION, copy: copyFor(zh) },
  render,
});

const codeStep = (props: Partial<Parameters<typeof CodeEntryDraft>[0]> = {}) => (
  <CodeEntryDraft
    email={account.email}
    code=""
    busy={null}
    locked={false}
    errorKey={null}
    cooldown={0}
    form="suggest"
    {...props}
  />
);

const totpStep = (props: Partial<Parameters<typeof TotpDraft>[0]> = {}) => (
  <TotpDraft
    email={account.email}
    code=""
    busy={null}
    locked={false}
    errorKey={null}
    form="suggest"
    {...props}
  />
);

const phone = (name: string, title: string, node: React.ReactNode, size?: [number, number]) =>
  bilingual(name, title, () => <OnPhone>{node}</OnPhone>, { size: size ?? [390, 844], status: 'proposed' });

const designFrames = frames([
  // ══ A · 常驻按钮：纯网页实现，四端都能做，今天就能做 ════════════════════════════
  // 替换：验证码输入框下方新增一个常驻的「粘贴验证码」按钮。其余一切不动。
  //       按下才读剪贴板；读取需要用户手势，这一点每个浏览器和 WebView 都一样。
  ...phone('A-button-phone', 'A 常驻按钮 · 手机（无需原生改动）', codeStep({ form: 'below' })),
  ...desk('A-button-desktop', 'A 常驻按钮 · 桌面账号窗口（无需原生改动）', () => codeStep({ form: 'below' })),
  // 替换：无。填满六位后按钮仍在，粘错可以再粘一次；提交规则沿用现状。
  ...phone('A-button-phone-ready', 'A 常驻按钮 · 已填满六位', codeStep({ form: 'below', code: CODE })),
  // 替换：无。小屏长邮箱下按钮不挤压格子、整列不溢出。
  ...phone('A-button-phone-small', 'A 常驻按钮 · 长邮箱与小屏', codeStep({ form: 'below', email: longEmail, cooldown: 15 }), [375, 667]),
  // 替换：两步验证验证码沿用同一处理，按钮放在原有 totpHint 之后；提示保持现位置不动。
  ...phone('A-button-2fa-phone', 'A 常驻按钮 · 两步验证验证码', totpStep({ form: 'below' })),
  // 替换：`AccountSecondFactorView` 的单行输入框上方出现同一个动作；字段、校验、提交条件都不动。
  ...desk('A-button-enroll-desktop', 'A 常驻按钮 · 启用验证器（单框保持不变）', () => (
    <EnrollCodeDraft code={CODE} busy={false} detected />
  )),

  // ══ B · 检测到验证码才出现的一次性建议：需要原生层先「发现」被复制的码 ══════════
  // 替换：输入框上方出现一次性胶囊「粘贴刚才复制的验证码」，按一下填入，几秒后自行消失；
  //       没检测到就什么都不显示，页面与现状完全一致。
  //       前提：App 原生层要能判断剪贴板里像是验证码。这是四端都没有的新能力，纯浏览器做不到。
  ...phone('B-suggest-phone', 'B 检测到才出现 · 手机（需原生新增检测）', codeStep({ detected: true })),
  ...desk('B-suggest-desktop', 'B 检测到才出现 · 桌面账号窗口（需原生新增检测）', () => codeStep({ detected: true })),
  // 替换：无。没检测到任何码时，这一页与今天逐像素相同——这是 B 的常态，不是空状态。
  ...phone('B-suggest-phone-idle', 'B 检测到才出现 · 没检测到时（即今天的样子）', codeStep({ detected: false })),
  // 替换：无。按下胶囊之后走的仍是现有流程：填入六位，然后由现有规则决定何时提交。
  ...phone('B-suggest-phone-filled', 'B 检测到才出现 · 按下后已填入六位', codeStep({ detected: false, code: CODE })),
  ...phone('B-suggest-2fa-phone', 'B 检测到才出现 · 两步验证验证码', totpStep({ detected: true })),

  // ══ C · 静默自动填：只有 macOS / Windows 原生层做得到 ═══════════════════════════
  // 替换：到达验证码页时字段已经填好，并新增一行说明是谁填的。
  //       iPhone 与网页做不到这一档（见文档矩阵）。这一行说明不可省：字段若自己填上却不说话，
  //       人分不清这是自己输的还是剪贴板里碰巧有的六位数字。提交规则仍沿用现状，不在此处改动。
  ...desk('C-silent-desktop', 'C 静默自动填 · 仅 macOS / Windows 可行', () => codeStep({ code: CODE, silent: true })),

  // ══ 读不到剪贴板时 ═════════════════════════════════════════════════════════════
  // 替换：无——这是按下动作后环境不给读剪贴板时新增的一行提示，说出这台设备上还能用的手势。
  //       已输入的内容保留，不清空、不报错。A 与 B 都需要这一态。
  ...phone('refused-phone', '读不到剪贴板 · 手机提示长按粘贴', codeStep({ form: 'below', refused: true })),
  ...desk('refused-desktop', '读不到剪贴板 · 桌面提示 ⌘V', () => codeStep({ form: 'below', refused: true })),

  // ══ 形态对照：按钮该放哪里 ═════════════════════════════════════════════════════
  // 对照：按钮放在格子同一行。六个 aspect-square 格子被挤窄，小屏上数字几乎贴边——不采用。
  compare('form-inline-phone', '对照 · 按钮与格子同行（挤压格子，不采用）', [390, 844], () => (
    <OnPhone>{codeStep({ form: 'inline' })}</OnPhone>
  )),
  // 对照：按钮只在输入框聚焦时出现。需要它的那一刻恰好是还没聚焦的时候，且出现时整列跳动——不采用。
  compare('form-focus-desktop-idle', '对照 · 仅聚焦时出现（未聚焦：什么都没有）', DESKTOP, () => (
    <OnDesktop>{codeStep({ form: 'focus' })}</OnDesktop>
  )),
  compare('form-focus-desktop-active', '对照 · 仅聚焦时出现（聚焦后：整列向下跳）', DESKTOP, () => (
    <OnDesktop>{codeStep({ form: 'focus', focused: true })}</OnDesktop>
  )),
  // 对照：系统键盘自己的粘贴条（现状，不改动）。它要等键盘弹出才可能出现，出现与否由系统判断，
  //       键盘还盖住页面下半部分。系统自带的验证码自动填充同样保留，两者都不被本轮任何方案取消。
  compare('system-bar-phone', '对照 · 系统键盘粘贴条（现状，保留不动）', [390, 844], () => (
    <OnPhone keyboard={<SystemKeyboard paste />}>{codeStep({ form: 'focus' })}</OnPhone>
  )),

  // ══ 可选项（超出本轮请求，等 Max 挑选）═════════════════════════════════════════
  // 可选项：把启用验证器的单框也换成与登录一致的六格。本轮主体里那一页保持原样。
  ...desk('option-enroll-cells-desktop', '可选项 · 启用验证器改用六格（本轮不默认包含）', () => (
    <EnrollCodeDraft code={CODE} busy={false} cells detected />
  )),
]);

export default designFrames;
