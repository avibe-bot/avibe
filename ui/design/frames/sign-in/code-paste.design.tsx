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
  type PasteForm,
} from '../../kit/sign-in-otp';
import { copyFor } from '../desktop/instances-fixtures';
import { account, bilingual, longEmail } from '../mobile-app/fixtures';

/**
 * A paste action for the App's 6-digit code field (Max, 2026-12-01). One field is shared by macOS,
 * Windows and iOS — the shared flow's `OtpCells` (`src/sign-in/screens.tsx`), drawn by the App's
 * React UI on every platform, including inside the iPhone App's WKWebView. So this is one design,
 * not three, and nothing here is a native iOS control.
 *
 * Today's shipped states are already drawn: `mobile-app/welcome/code-*` (phone), `desktop/sign-in/code`
 * (account window), `desktop/instances/enroll-*` (turning an authenticator on). Compare each proposal
 * with those; this file holds only what changes.
 *
 * What it does NOT change: the hidden `autocomplete="one-time-code"` input stays, so the system
 * keyboard's own suggestion bar, iOS's code autofill and ⌘V keep working exactly as they do; the
 * validation, the 6-digit limit, the Verify action and every error stay as they are. Pasting runs
 * the field's own `onChange`, so where the caller already verifies a completed code by itself
 * (`useSignInFlow`: the email code and the authenticator code, unless an operation holds the step),
 * a paste goes straight to verifying — that is today's behaviour, not something this adds. Where
 * the caller waits for the button (a binding's verification, authenticator setup, the website), it
 * keeps waiting. Nothing here proposes new auto-submission.
 *
 * Sample codes are `123456`, the digits the shipped frames already use. No frame shows real
 * clipboard contents.
 *
 * avibe.bot's website signs in through a different field in a different repository (one
 * letter-spaced input, `app/login/login-form.tsx`); its frames live there.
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
    form="below"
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
    form="below"
    {...props}
  />
);

const phone = (name: string, title: string, node: React.ReactNode, size?: [number, number]) =>
  bilingual(name, title, () => <OnPhone>{node}</OnPhone>, { size: size ?? [390, 844], status: 'proposed' });

const designFrames = frames([
  // ── The proposal, on the phone ──────────────────────────────────────────────
  // 替换：验证码格子下方新增「粘贴验证码」按钮；删除与字段标签逐字重复的 `mobileApp.code.hint`；
  //       页脚从「可直接粘贴验证码，也可以检查垃圾邮件文件夹。」收为只讲垃圾邮件一句。
  ...phone('paste-phone-sent', '邮箱验证码 · 粘贴按钮常驻（推荐）', codeStep()),
  // 替换：无。按钮在六位输入满后保持可用，便于粘错后再粘一次。
  ...phone('paste-phone-ready', '邮箱验证码 · 已填满六位', codeStep({ code: CODE })),
  // 替换：无。错误态下按钮仍可用，是重试最快的一条路。
  ...phone('paste-phone-invalid', '邮箱验证码 · 验证码不正确', codeStep({ code: '123455', errorKey: 'mobileApp.code.invalid' })),
  // 替换：验证中，按钮与格子一同禁用（沿用现有 locked 行为，不新增状态）。
  ...phone('paste-phone-verifying', '邮箱验证码 · 验证中', codeStep({ code: CODE, busy: 'verify', locked: true })),
  // 替换：无。小屏长邮箱下检查按钮不挤压格子、整列不溢出。
  ...phone('paste-phone-small', '邮箱验证码 · 长邮箱与小屏', codeStep({ email: longEmail, cooldown: 15 }), [375, 667]),

  // ── The proposal, in the desktop account window ─────────────────────────────
  // 替换：同上三条（新增按钮、删除重复 hint、收紧页脚）。桌面上按钮也取代了「⌘V 能用但没人知道」。
  ...desk('paste-desktop-sent', '邮箱验证码 · 桌面账号窗口', () => codeStep()),
  ...desk('paste-desktop-ready', '邮箱验证码 · 桌面 · 已填满六位', () => codeStep({ code: CODE })),

  // ── Two-step verification: the same field, the same action ──────────────────
  // 替换：两步验证验证码格子下方同样新增按钮，放在原有 `totpHint` 之后；该提示保持现位置不动
  //       （它说的是验证码从哪来，不是字段标签的重复）。恢复码是自由文本、不是六位数字，不加按钮。
  ...phone('paste-2fa-phone', '两步验证 · 验证器验证码 + 粘贴', totpStep()),
  ...desk('paste-2fa-desktop', '两步验证 · 桌面 · 验证器验证码 + 粘贴', () => totpStep({ code: CODE })),

  // ── Turning an authenticator on (desktop account window) ────────────────────
  // 替换：`AccountSecondFactorView` 的单行输入框下方新增同一个按钮。字段、校验、提交条件都不动。
  ...desk('paste-enroll-desktop', '启用验证器 · 单框保持不变，只加粘贴按钮', () => <EnrollCodeDraft code={CODE} busy={false} />),

  // ── Clipboard refused ───────────────────────────────────────────────────────
  // 替换：无——这是按下按钮后环境不给读剪贴板时的新增一行提示，说出这台设备上还能用的手势。
  //       已输入的内容保留，不清空、不报错。
  ...phone('paste-phone-refused', '邮箱验证码 · 读不到剪贴板（手机提示长按粘贴）', codeStep({ refused: true })),
  ...desk('paste-desktop-refused', '邮箱验证码 · 读不到剪贴板（桌面提示 ⌘V）', () => codeStep({ refused: true })),

  // ── Optional, not part of the proposal ──────────────────────────────────────
  // 可选项（超出本轮请求，等 Max 挑选）：把启用验证器的单框也换成与登录一致的六格。
  ...desk('option-enroll-cells-desktop', '可选项 · 启用验证器改用六格（本轮不默认包含）', () => (
    <EnrollCodeDraft code={CODE} busy={false} cells />
  )),

  // ── Comparisons that pick the form ──────────────────────────────────────────
  // 对照：按钮放在格子同一行。六个 aspect-square 格子被挤窄，小屏上数字几乎贴边——不采用。
  compare('form-inline-phone', '对照 · 按钮与格子同行（挤压格子，不采用）', [390, 844], () => (
    <OnPhone>{codeStep({ form: 'inline' as PasteForm })}</OnPhone>
  )),
  // 对照：按钮只在输入框聚焦时出现。需要它的那一刻恰好是还没聚焦的时候，且出现时整列跳动——不采用。
  compare('form-focus-desktop-idle', '对照 · 仅聚焦时出现（未聚焦：什么都没有）', DESKTOP, () => (
    <OnDesktop>{codeStep({ form: 'focus' as PasteForm })}</OnDesktop>
  )),
  compare('form-focus-desktop-active', '对照 · 仅聚焦时出现（聚焦后：整列向下跳）', DESKTOP, () => (
    <OnDesktop>{codeStep({ form: 'focus' as PasteForm, focused: true })}</OnDesktop>
  )),
  // 对照：只靠系统键盘的粘贴条（现状）。它要等键盘弹出才可能出现，出现与否由系统判断，
  //       键盘还盖住页面下半部分的「重新发送」与说明——它是补充，不能当入口。
  compare('system-bar-phone', '对照 · 只靠系统键盘粘贴条（现状，键盘弹出后才可能出现）', [390, 844], () => (
    <OnPhone keyboard={<SystemKeyboard paste />}>{codeStep({ form: 'focus' as PasteForm })}</OnPhone>
  )),
]);

export default designFrames;
