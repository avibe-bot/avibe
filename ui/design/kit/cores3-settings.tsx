import { ArrowLeft, BookOpen, ChevronRight, Cpu } from 'lucide-react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { SettingsPageShell } from '@/components/settings/SettingsPageShell';
import { CompactSelect, SettingsPanel, SettingsRow } from '@/components/settings/SettingsPrimitives';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { CopyButton } from '@/components/ui/copy-button';

import { useDraft } from './draft';

export const EXPERIMENTAL_PATH = '/settings/experimental';
export const VOICEBOX_PATH = `${EXPERIMENTAL_PATH}/voicebox`;
const GUIDE = 'https://github.com/avibe-bot/avibe/blob/master/packaging/avibe-device/README.md';
const HOST = '192.168.1.10';
const PORT = 8765;

/** What the page draws. A real page reads the same shape from the host, which owns the plugin. */
export type VoiceboxState =
  | { kind: 'not-installed' }
  | { kind: 'unpaired'; accepting: boolean; wrongCode?: boolean }
  | { kind: 'paired'; running: boolean };

const OTA_URL = `http://${HOST}:${PORT}/device/ota`;

const DEVICE = { name: 'Vibey', id: 'a0:85:e3:4c:11:92', bot: 'Vibey' };

/** New row only; the frame renders the shipped experiments above it. */
export function VoiceboxExperimentRow() {
  const d = useDraft();
  return (
    <Link
      to={VOICEBOX_PATH}
      data-experiment="voicebox"
      className="flex min-h-16 items-center gap-3 rounded-b-lg border border-border bg-surface px-4 py-3.5 hover:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring md:px-5"
    >
      <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
        <Cpu aria-hidden className="size-4 text-mint-ink" />
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="text-sm font-semibold text-foreground">{d('语音硬件设备', 'Voice hardware')}</span>
        <span className="text-xs leading-relaxed text-muted">
          {d('用支持语音对话的硬件设备和AI伙伴聊天', 'Talk to an AI partner using voice-enabled hardware.')}
        </span>
      </span>
      <ChevronRight aria-hidden className="size-4 shrink-0 text-muted" />
    </Link>
  );
}

/**
 * Not paired yet. The board earns the binding, not the owner: once it is pointed at this
 * computer it shows and speaks a six-digit code, and typing that code is itself proof the board
 * is talking to this machine. No MAC to look up, no window to race, nothing to confirm after.
 * It can only reach us while this computer's connection point is on — the same switch the paired
 * panel carries — so an owner who has not turned it on is told that instead of a dead code box.
 */
function PairPanel({ accepting, wrongCode }: { accepting: boolean; wrongCode?: boolean }) {
  const d = useDraft();
  const digits = wrongCode ? ['3', '9', '1', '2', '0', '7'] : ['3', '9', '1', '', '', ''];
  return (
    <>
      <SettingsPanel
        title={d('配对设备', 'Pair a device')}
        description={accepting
          ? d(
            '这个 Avibe 还没配过设备。在板子自己的 Wi-Fi 设置页里，把 OTA 地址填成下面这个；它联网之后，屏幕上就会出现六位数字。',
            'This Avibe has no paired device yet. In the board’s own Wi-Fi setup page, point its OTA address at the one below; once it is online, six digits appear on its screen.',
          )
          : d(
            '这个 Avibe 还没配过设备。先开启这台电脑的接入，板子联网后才拿得到配对用的六位数字。',
            'This Avibe has no paired device yet. Turn on this computer’s connection point first — only then can a board reach it and get its six digits.',
          )}
        descriptionFullWidth
      >
        {/* The precondition, not a footnote: the pinned CoreS3 build rejects activation outright,
            so a board on it never shows a code and the page must not imply otherwise. */}
        <SettingsRow
          title={d('板子上的固件', 'Firmware on the board')}
          description={d(
            '要能显示配对数字的固件。我们现在固定的那版 CoreS3 固件还不支持，得先刷新的。',
            'It needs firmware that can show a pairing code. The CoreS3 build we currently pin does not, so flash a newer one first.',
          )}
          control={(
            <Button asChild variant="text" className="min-h-11">
              <a href={GUIDE} target="_blank" rel="noreferrer">{d('怎么刷', 'How to flash')}</a>
            </Button>
          )}
        />
        <SettingsRow
          title={d('OTA 地址', 'OTA address')}
          description={d('连上板子自己的热点，在它的设置页里填这个地址。', 'Join the board’s own hotspot and set this address in its setup page.')}
          meta={OTA_URL}
          control={<CopyButton value={OTA_URL} label={null} className="min-h-11 min-w-11" aria-label={d('复制 OTA 地址', 'Copy OTA address')} />}
        />
        <SettingsRow
          title={d('由谁来回答', 'Who answers')}
          description={d('设备用这个伙伴的名字和模型说话。', 'The device speaks with this partner’s name and model.')}
          control={(
            <CompactSelect className="w-full md:w-[190px]" defaultValue="main" aria-label={d('由谁来回答', 'Who answers')}>
              <option value="main">Vibey</option>
            </CompactSelect>
          )}
        />
        {accepting ? (
          <div className="flex flex-col gap-3 px-5 py-4">
            <p className="text-sm font-medium text-foreground">{d('输入屏幕上的六位数字', 'Enter the six digits on its screen')}</p>
            <div className="flex gap-2" role="group" aria-label={d('六位激活码', 'Six-digit code')}>
              {digits.map((digit, index) => (
                <span
                  key={index}
                  className={`grid size-12 place-items-center rounded-lg border text-lg font-semibold tabular-nums ${
                    wrongCode ? 'border-pink/45 bg-pink/[0.06] text-foreground' : 'border-edge bg-field text-foreground'
                  }`}
                >
                  {digit}
                </span>
              ))}
            </div>
            {/* The slot is always in flow: an error must not shove the button out from under a finger. */}
            <p className={`min-h-4 text-xs leading-relaxed ${wrongCode ? 'text-pink-ink' : 'text-muted'}`}>
              {wrongCode
                ? d('这个码不对，或者已经过期了。板子屏幕上现在显示的才算数。', 'That code is wrong or has expired. Whatever the board shows now is the one that counts.')
                : d('数字会过一阵换一次，以屏幕上当前显示的为准。', 'The digits change from time to time; go by what the screen shows now.')}
            </p>
            <Button variant="brand" className="min-h-11 w-fit">{d('绑定', 'Bind')}</Button>
          </div>
        ) : (
          <div className="flex flex-col gap-3 px-5 py-4">
            <p className="text-xs leading-relaxed text-muted">
              {d('开启之后，这台电脑会在家里的网络上等板子来拿数字。还没有设备能连上来。', 'Once on, this computer waits on your home network for a board to come for its digits. Nothing can connect yet.')}
            </p>
            <Button variant="brand" className="min-h-11 w-fit">{d('开启接入', 'Turn on')}</Button>
          </div>
        )}
      </SettingsPanel>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] leading-relaxed text-muted">
        <span>{accepting
          ? d('屏幕上没有数字？先确认它开机、连上了 Wi-Fi，OTA 地址填的是上面这个。', 'No digits on screen? Check that it is powered on, joined your Wi-Fi, and points at the OTA address above.')
          : d('OTA 地址要在板子自己的热点里填，先复制好再去连它。', 'The OTA address goes into the board’s own hotspot page, so copy it before you join that hotspot.')}</span>
        <a className="font-medium text-mint-ink underline underline-offset-2" href={GUIDE} target="_blank" rel="noreferrer">
          {d('板子怎么操作', 'Board steps')}
        </a>
      </div>
    </>
  );
}

/** Paired: what this computer holds for the board, and the one switch that matters. */
function DevicePanel({ running }: { running: boolean }) {
  const d = useDraft();
  return (
    <>
      <SettingsPanel title={d('已配对的设备', 'Paired device')}>
        {/* Bound is not connected. The binding is a record this computer holds; whether the board
            ever collected its credential, and whether it is online now, are not the same fact. */}
        <SettingsRow
          title={DEVICE.name}
          description={d(
            '这台电脑记下了这台板子。它有没有取到凭据、现在在不在线，这里都看不到。',
            'This computer has a record of this board. Whether it has collected its credential, and whether it is online now, are not visible here.',
          )}
          meta={DEVICE.id}
        />
        <SettingsRow
          title={d('这台电脑的接入', 'Connection point on this computer')}
          description={running
            ? d('板子现在可以连上来。', 'The board can connect now.')
            : d('开启后板子才能连上来。', 'The board can connect once you turn this on.')}
          control={running
            ? <Badge variant="success">{d('已开启', 'On')}</Badge>
            : <Badge variant="secondary">{d('已停止', 'Off')}</Badge>}
        />
        <SettingsRow
          title={d('由谁来回答', 'Who answers')}
          description={running
            ? d('停止后可以更换。', 'Stop it first to change this.')
            : d('设备用这个伙伴的名字和模型说话。', 'The device speaks with this partner’s name and model.')}
          control={(
            <CompactSelect
              className="w-full md:w-[190px]"
              defaultValue="main"
              disabled={running}
              aria-label={d('由谁来回答', 'Who answers')}
            >
              <option value="main">{DEVICE.bot}</option>
            </CompactSelect>
          )}
        />
        <SettingsRow
          title={d('OTA 地址', 'OTA address')}
          meta={OTA_URL}
          control={<CopyButton value={OTA_URL} label={null} className="min-h-11 min-w-11" aria-label={d('复制 OTA 地址', 'Copy OTA address')} />}
        />
        {/* One row: the state switch leads, the irreversible action sits apart from it. */}
        <div className="flex flex-wrap items-center gap-3 px-5 py-4">
          {running
            ? <Button variant="secondary" className="min-h-11">{d('停止', 'Stop')}</Button>
            : <Button variant="brand" className="min-h-11">{d('开启', 'Turn on')}</Button>}
          <Button variant="destructive-soft" className="min-h-11 ml-auto">{d('取消配对', 'Unpair')}</Button>
        </div>
      </SettingsPanel>
      <p className="text-[11px] leading-relaxed text-muted">
        {d(
          '设备上的对话和 Avibe 里的聊天分开，也不能执行任务。',
          'Device conversations stay separate from your Avibe chats and can’t run tasks.',
        )}
      </p>
    </>
  );
}

/** Not installed: the only state where a guide is the honest next step. */
function InstallPanel() {
  const d = useDraft();
  return (
    <SettingsPanel
      variant="preference"
      title={d('先在这台电脑上安装语音硬件支持', 'Install voice hardware support on this computer')}
      description={d(
        '语音硬件需要一个单独的插件，只能在运行 Avibe 的 Mac 或 Linux 电脑上安装。装好后回到这里配对。',
        'Voice hardware needs a separate plugin on the Mac or Linux computer running Avibe. Come back here to pair once it is installed.',
      )}
    >
      <div className="flex flex-col items-start gap-4">
        <Button asChild variant="brand" className="min-h-11">
          <a
            href={GUIDE}
            target="_blank"
            rel="noreferrer"
            aria-label={d('打开安装指南（英文，在新标签页打开）', 'Open install guide (opens in a new tab)')}
          >
            <BookOpen aria-hidden />
            {d('打开安装指南（英文）', 'Open install guide')}
          </a>
        </Button>
        <div className="flex flex-wrap items-center gap-3">
          <Button variant="secondary" className="min-h-11">{d('装好了，重新检查', 'Installed — check again')}</Button>
        </div>
        <p className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-[11px] leading-relaxed text-muted">
          {d('检查不到的话，在那台电脑的终端跑：', 'If the check still finds nothing, run this in that computer’s terminal:')}
          <code className="rounded-sm bg-field px-1.5 py-0.5 font-mono text-[11px] text-foreground">vibe device voicebox status</code>
        </p>
      </div>
    </SettingsPanel>
  );
}

export function VoiceboxSettingsPage({ state }: { state: VoiceboxState }) {
  const d = useDraft();
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-4">
      {/* On phone, the shipped Settings header already goes back to Experimental. */}
      <Link
        to={EXPERIMENTAL_PATH}
        className="hidden w-fit items-center gap-1.5 rounded-sm text-xs font-medium text-muted hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring md:inline-flex"
      >
        <ArrowLeft aria-hidden className="size-3.5" />
        {t('settings.sections.experimental')}
      </Link>
      <SettingsPageShell
        activeTab="experimental"
        title={d('语音硬件设备', 'Voice hardware')}
        subtitle={d(
          '把一台支持语音对话的硬件设备配对到这台电脑，用它和 AI 伙伴说话。现在支持 M5Stack CoreS3。',
          'Pair voice-enabled hardware with this computer and talk to an AI partner through it. M5Stack CoreS3 is supported.',
        )}
      >
        {state.kind === 'not-installed' && <InstallPanel />}
        {state.kind === 'unpaired' && <PairPanel accepting={state.accepting} wrongCode={state.wrongCode} />}
        {state.kind === 'paired' && <DevicePanel running={state.running} />}
      </SettingsPageShell>
    </div>
  );
}
