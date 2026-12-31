// Hold the composer to talk, on a phone (owner direction, 2026-11-02), as on the center of the
// tab bar: the box lights from 100 ms, hold 200 ms (moving 10 px first lets the page scroll); the
// card and the haptic come once the microphone is capturing (11-20), slide up 80 px to arm cancel
// (back under 60 px disarms), release to send to this conversation. It records only while the
// composer is empty and the keyboard is down; a tap raises the keyboard, and once it is up, or
// there is text, a long press is the system's (caret, selection, Paste).
// Every part is shipped; a frame sets the hold's state the way `useHoldToTalk` reports it.
import type { ReactNode } from 'react';

import type { ComposerHoldView } from '@/components/voice/ComposerHold';

import { frames } from '../../frame';
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { HeldComposer, SoftKeyboard, SystemEditMenu, type HeldTarget } from '../../shell/HeldComposer';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { csoDenseMessages, csoFixtures, csoSentMessages, said, saidLong, saidSession, sessionFixtures, staged, typed } from './fixtures';

const cso: HeldTarget = { bot: 'cso' };

const frame = (
  name: string,
  title: string,
  render: () => ReactNode,
  fixtures: WorkbenchFixtures = csoFixtures(),
  size: [number, number] = [390, 844],
  route = '/chat/ses_cso',
) => ({
  name,
  title,
  width: size[0],
  height: size[1],
  status: 'shipped' as const,
  fixtures,
  route,
  render,
});

const hold = (state: Partial<ComposerHoldView>, extra: { attachments?: string[]; to?: HeldTarget } = {}) => () => (
  <PhoneConversation overlay={<HeldComposer pointer="touch" to={extra.to ?? cso} hold={state} attachments={extra.attachments} />} />
);

/** The conversation above the keyboard, the way the visual viewport shrinks when it rises. */
const withKeyboard = (overlay?: ReactNode) => () => (
  <div className="flex h-full flex-col bg-background">
    <div className="relative min-h-0 flex-1 transform-gpu">
      <PhoneConversation overlay={overlay} />
    </div>
    <SoftKeyboard />
  </div>
);

const small: [number, number] = [375, 667];
const narrow: [number, number] = [320, 667];
const recording = { phase: 'recording', text: said.text, stash: said.stash, seconds: 6 } as const;

const designFrames = frames([
  frame('a-idle', '1 · 静止：输入框为空、键盘没弹起，占位提示「给首席安全官发消息，或按住说话」', () => <PhoneConversation />),
  frame('b-pressed', '2 · 按下 100ms 后输入框亮起（未到 200ms：松开 = 点一下，弹出键盘）', hold({ phase: 'pressing', progress: 0.5 })),
  frame('b-waiting', '2b · 按满 200ms，等麦克风开始收音（iPhone 上约 0.5 秒，最长约 1 秒）：输入框保持按下，没有卡片也不震动', hold({ phase: 'pressing', progress: 1 })),
  frame('c-starting', '2c · iOS App 已识别长按，但麦克风超过 300ms 还没出声：卡片先亮起并显示「正在开麦…」，出声震动后切到正在听，卡片尺寸不变', hold({ phase: 'starting', seconds: 0 })),
  frame('c-listening', '3 · 麦克风开始收音：轻震一下，开始录音，还没出字', hold({ phase: 'listening', seconds: 1 })),
  frame('d-recording', '4 · 录音中：实时转写，上滑取消 · 松开发送', hold(recording)),
  frame('d-recording-no-live', '4e · 实时转写连不上（或说了几秒话却一直没出字）：卡片安静地说明，松手后整段识别，说的话都留着', hold({ phase: 'recording', seconds: 23, liveUnavailable: true })),
  frame('d-recording-weak-empty', '4h · 弱网无回音（320 宽、还没出字）：预览处直接显示弱网提示，不叠实时不可用，录音不停', hold({ phase: 'listening', seconds: 4, weakConnection: true, liveUnavailable: true }), csoFixtures(), narrow),
  frame('d-recording-weak-words', '4i · 弱网中途断流（320 宽、已有前文）：保留已出文字，下方一行显示弱网提示，不叠实时不可用', hold({ phase: 'recording', text: said.text, seconds: 8, weakConnection: true, liveUnavailable: true }), csoFixtures(), narrow),
  frame('d-recording-recorder', '4f · 这台设备的实时音频卡住了（iOS 在 48k 停止渲染，换采样率也不行）：改用系统录音，没有实时文字和音量，波形静止；卡片说明松手后整段识别', hold({ phase: 'listening', seconds: 5, liveUnavailable: true, captureState: 'recorder' })),
  frame('d-recording-no-sound', '4g · 系统录音也收不到麦克风的声音：卡片说「麦克风没有声音」，波形压平；录音不会自己结束', hold({ phase: 'listening', seconds: 4, liveUnavailable: true, captureState: 'no_sound' })),
  frame('d-recording-long', '4b · 说得很长：转写区滚动，停在最新一行，不限时长', hold({ phase: 'recording', text: saidLong.text, stash: saidLong.stash, seconds: 48 })),
  frame('d-recording-attachment', '4c · 只放了附件、没有文字：照样按住录音，附件和语音一起发', hold(recording, { attachments: [staged] })),
  frame('e-armed', '5 · 滑到取消（正上方）：取消按钮亮红，文字加删除线，松开取消（不可撤销）', hold({ ...recording, phase: 'armed', over: 'cancel', seconds: 7 })),
  frame('e-over-lock', '5b · 滑到锁定（左上方）：锁定按钮亮青，松开进入锁定录音', hold({ ...recording, over: 'lock', seconds: 7 })),
  frame('e-over-edit', '5c · 滑到编辑（右上方）：编辑按钮高亮，松开整理后放进输入框', hold({ ...recording, over: 'edit', seconds: 7 })),
  frame('f-locked-starting', '6a · 开麦中已锁定（手指松开，仍在等麦克风出声）：卡片显示「正在开麦…」，不显示「点击发送」提示，出声后切到正在听', hold({ phase: 'locked', micStarting: true, seconds: 0 })),
  frame('f-locked', '6 · 已锁定（输入框入口）：三枚按钮统一为半透明毛玻璃，左上方为薄荷毛玻璃发送钮，取消与编辑可点按，输入框右端发送保留', hold({ ...recording, phase: 'locked', seconds: 8 })),
  frame('f-locked-over-text', '6d · 已锁定（密集对话文字上方）：验证三枚半透明毛玻璃按钮在深浅色正文上的可读性', hold({ ...recording, phase: 'locked', seconds: 8 }), csoFixtures({ messages: csoDenseMessages })),
  frame('f-locked-warn', '6b · 锁定最后 30 秒：发送钮与顶部标签转金提示 5 分钟上限', hold({ ...recording, phase: 'locked', seconds: 280 })),
  frame('f-settling', '6c · 松开：整理最终文字（最长 20 秒）；「正在整理…」这一行末尾有个灰色的叉，点它立即停下、不发送', hold({ phase: 'settling', text: said.final, seconds: 8 })),
  frame('g-edit', '7 · 从输入框编辑：整理后的文字落在输入框里，光标在末尾，键盘升起', withKeyboard(), csoFixtures({ draft: said.final, hint: false })),
  frame('g-sent', '8 · 已发送：消息直接进了对话，带「语音」标记（伙伴对话不排队），首席安全官开始工作；占位是「首席安全官 正在处理…」，照样可以按住说话', () => <PhoneConversation />, csoFixtures({ messages: csoSentMessages, running: true })),
  frame('h-cancelled', '× · 在取消区松开（或整理中点叉，录音不到 3 秒或没听到说话）：没有发送', hold({ outcome: 'cancelled' })),
  frame('h-cancelled-undo', '× · 锁定时点取消：立即取消，约 5 秒内显示「已取消 · 撤销」可将录音带回锁定态', hold({ outcome: 'cancelled', canUndoCancel: true })),
  frame('h-cancelled-kept', '× · 整理中点了叉，录音里有说话、超过 3 秒：没有发送，录音留在这台设备上，提示消失后出现在输入框上方「还没转写的语音」里', hold({ outcome: 'kept' })),
  frame('i-too-short', '× · 太短（不到 0.5 秒）或没听到说话：没有发送', hold({ outcome: 'too-short' })),
  frame('i-no-sound', '× · 麦克风一点声音都没收到（不是没说话）：没有发送', hold({ outcome: 'no-sound' })),
  frame('i-mic-busy', '× · 麦克风被系统或其他应用占用（通话、其他录音）：没有发送', hold({ outcome: 'mic-busy' })),
  frame('j-asking', '× · 系统询问麦克风权限（主屏 App 会反复问）：这一次不录音', hold({ outcome: 'asking' })),
  frame('k-denied', '× · 麦克风被拒绝：说明去哪里打开，可以直接打字', hold({ outcome: 'denied' })),
  frame('l-unavailable', '× · 语音服务暂时不可用：可以直接打字', hold({ outcome: 'unavailable' })),
  frame('m-interrupted', '× · 录音中断（断网、语音服务断开、App 切到后台）：文字保留，发送或重试；处理前不能再按住录音', hold({ phase: 'interrupted', interruptReason: 'dropped', text: said.text + said.stash, seconds: 9 }), csoFixtures({ hint: false })),
  frame('m-interrupted-empty', '× · 中断时一个字都还没转出来（实时转写一直没连上，回退也失败）：卡片如实说「还没有文字」，录音保留，只能重试或不要', hold({ phase: 'interrupted', interruptReason: 'dropped', seconds: 142 }), csoFixtures({ hint: false })),
  frame('n-keyboard-up', '规则 · 键盘弹起后：长按交给系统（光标、粘贴），不录音；提示不再显示', withKeyboard(<SystemEditMenu items={['粘贴', '自动填充']} />), csoFixtures({ hint: false })),
  frame('n-has-text', '规则 · 输入框有字：长按交给系统（选择、粘贴），不录音', () => (
    <PhoneConversation overlay={<SystemEditMenu items={['选择', '全选', '粘贴']} />} />
  ), csoFixtures({ draft: typed })),
  frame('o-session', '普通会话也一样：发到这个会话', hold({ phase: 'recording', text: saidSession.text, stash: saidSession.stash, seconds: 4 }, { to: { session: '修复中途断缓存' } }), sessionFixtures(), [390, 844], '/chat/ses_demo_cache'),
  frame('o-session-long-title-holding', '长会话标题 · 按住录音：标题省略截断，计时不折行', hold({ phase: 'recording', text: saidSession.text, stash: saidSession.stash, seconds: 6 }, { to: { session: 'Issue #4696: config.json schema migration and fallback tests' } }), sessionFixtures(), [390, 844], '/chat/ses_demo_cache'),
  frame('o-session-long-title-locked', '长会话标题 · 已锁定：标题省略截断，「锁定中 0:06」胶囊单行不收缩', hold({ phase: 'locked', text: saidSession.text, stash: saidSession.stash, seconds: 6 }, { to: { session: 'Issue #4696: config.json schema migration and fallback tests' } }), sessionFixtures(), [390, 844], '/chat/ses_demo_cache'),
  frame('p-idle-small', '1 · 静止 · 小屏 375×667', () => <PhoneConversation />, csoFixtures(), small),
  frame('q-recording-small', '4 · 录音中 · 小屏 375×667', hold(recording), csoFixtures(), small),
  frame('r-armed-small', '5 · 取消待定 · 小屏 375×667', hold({ ...recording, phase: 'armed', seconds: 7 }), csoFixtures(), small),
]);

export default designFrames;
