import { ArrowLeft, BookOpen, ChevronDown, ChevronRight, Cpu } from 'lucide-react';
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
  | { kind: 'unpaired'; accepting: boolean; wrongCode?: boolean; guideOpen?: boolean }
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
function PairPanel({ accepting, wrongCode, guideOpen }: { accepting: boolean; wrongCode?: boolean; guideOpen?: boolean }) {
  const d = useDraft();
  const digits = wrongCode ? ['3', '9', '1', '2', '0', '7'] : ['3', '9', '1', '', '', ''];
  return (
    <>
      <SettingsPanel
        title={d('配对设备', 'Pair a device')}
        description={accepting
          ? d(
            '语音硬件联网之后，屏幕上会显示六位数字，输进来就绑上了。',
            'Once the voice hardware is online it shows six digits on its screen. Type them here and it is bound.',
          )
          : d(
            '默认不接受任何语音硬件。先开启接入，它才来得了。',
            'No voice hardware is accepted by default. Turn on this computer’s connection point so yours can reach it.',
          )}
        descriptionFullWidth
      >
        {/* The code box comes first and nothing is allowed above it: an owner who already has
            digits on the screen should be able to finish without reading anything. */}
        {accepting ? (
          <div className="flex flex-col gap-3 px-5 py-4">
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
                ? d('这个码不对，或者已经过期了。语音硬件屏幕上现在显示的才算数。', 'That code is wrong or has expired. Whatever the voice hardware shows now is the one that counts.')
                : d('数字会过一阵换一次，以屏幕上当前显示的为准。', 'The digits change from time to time; go by what the screen shows now.')}
            </p>
            <Button variant="brand" className="min-h-11 w-fit">{d('绑定', 'Bind')}</Button>
          </div>
        ) : (
          <div className="flex flex-col gap-3 px-5 py-4">
            {/* Two different things, and the copy must not blur them: a board may ask for a code,
                and a board may talk. Turning this on allows only the first. */}
            <p className="text-xs leading-relaxed text-muted">
              {d(
                '开启之后，语音硬件可以来要一个配对码。在你把码输进来之前，它还不能用来说话。',
                'Once on, voice hardware can come and ask for a pairing code. Until you enter that code here, it still can’t be used to talk.',
              )}
            </p>
            <Button variant="brand" className="min-h-11 w-fit">{d('开启接入', 'Turn on')}</Button>
          </div>
        )}
        {/* Below the code box on purpose: choosing a partner must never stand between an owner
            and the digits they are already looking at. */}
        <SettingsRow
          title={d('由谁来回答', 'Who answers')}
          description={d('设备用这个伙伴的名字和模型说话。', 'The device speaks with this partner’s name and model.')}
          control={(
            <CompactSelect className="w-full md:w-[190px]" defaultValue="main" aria-label={d('由谁来回答', 'Who answers')}>
              <option value="main">Vibey</option>
            </CompactSelect>
          )}
        />
        {/* Whatever you can turn on you can turn off, in the same place. Without this an owner who
            gives up halfway has left a listener open on the LAN with no way back. */}
        {accepting && (
          <div className="flex flex-wrap items-center gap-3 px-5 py-4">
            <p className="text-xs leading-relaxed text-muted">
              {d('接入已开启，语音硬件可以来要配对码了。', 'The connection point is on; voice hardware can come for a pairing code.')}
            </p>
            <Button variant="secondary" className="ml-auto min-h-11">{d('停止接入', 'Turn off')}</Button>
          </div>
        )}
      </SettingsPanel>
      <BoardGuide open={guideOpen} />
    </>
  );
}

/**
 * Collapsed by default: an owner who can already see digits never opens it. Everything that
 * happens on the board lives in here, including the OTA address — the board is configured in its
 * own setup page, over its own hotspot, and Avibe never asks for a Wi-Fi name or password.
 */
function BoardGuide({ open }: { open?: boolean }) {
  const d = useDraft();
  const step = 'flex gap-3 text-xs leading-relaxed text-muted';
  const num = 'grid size-5 shrink-0 place-items-center rounded-full bg-field text-[11px] font-semibold text-foreground';
  return (
    <details className="group rounded-lg border border-border bg-surface px-5 py-4" open={open}>
      <summary className="flex cursor-pointer list-none items-center gap-1.5 text-sm font-medium text-mint-ink">
        <ChevronDown aria-hidden className="size-4 transition-transform group-open:rotate-180" />
        {d('屏幕上没看到数字？', 'No digits on the screen?')}
      </summary>
      <div className="mt-4 flex flex-col gap-4">
        {/* States the requirement in something the owner can check on the board itself, and stops
            there. No "flash a newer one" link until a published firmware and real flashing steps
            exist to link to — a promised next step with no destination is worse than none. */}
        <div className={step}>
          <span className={num}>1</span>
          <span>{d(
            '语音硬件的固件要支持配对码——就是联网后屏幕上自己显示六位数字的那种。出厂自带的固件不一定支持。',
            'The voice hardware needs firmware that supports pairing codes — the kind that puts six digits on its own screen once it is online. The firmware it ships with may not.',
          )}</span>
        </div>
        <div className={step}>
          <span className={num}>2</span>
          <span>
            {d(
              '用手机连语音硬件自己的热点，名字像 Vibey-xxxx。连接时要输入密码，密码这会儿就显示在语音硬件的屏幕上。连上之后，在弹出的页面里把它接进你家的 Wi-Fi——这一步在设备上做，Avibe 不经手你家的 Wi-Fi 密码。',
              'Join the voice hardware’s own hotspot from your phone — it is named something like Vibey-xxxx. Joining it asks for a password, and the voice hardware is showing that password on its screen right then. Once joined, connect it to your home Wi-Fi on the page that opens: that happens on the device, and Avibe never handles your home Wi-Fi password.',
            )}
            {/* Two different secrets appear on the same small screen at different moments. Saying
                so once here costs a line and saves the owner from typing one into the other. */}
            <span className="mt-1 block text-[11px]">
              {d(
                '这个热点密码和后面要输进 Avibe 的六位数字不是一回事。',
                'That hotspot password is not the six digits you will type into Avibe later.',
              )}
            </span>
          </span>
        </div>
        <div className="flex flex-col gap-2">
          <div className={step}>
            <span className={num}>3</span>
            <span>{d(
              '还在那个页面里，打开「高级选项」，把 OTA 地址改成这台电脑的地址：',
              'Still on that page, open Advanced options and set the OTA address to this computer’s:',
            )}</span>
          </div>
          <div className="ml-8 flex items-center gap-2">
            {/* Wraps rather than truncates: on a phone this is the one string the owner has to
                get exactly right on another device, so it is never allowed to end in an ellipsis. */}
            <code className="min-w-0 flex-1 break-all rounded-md border border-edge bg-field px-3 py-2 font-mono text-xs text-foreground">{OTA_URL}</code>
            <CopyButton value={OTA_URL} label={null} className="min-h-11 min-w-11" aria-label={d('复制 OTA 地址', 'Copy OTA address')} />
          </div>
        </div>
        <div className={step}>
          <span className={num}>4</span>
          <span>{d(
            '语音硬件联网之后再过一会儿，屏幕上才会出现六位数字——联上网不等于马上有码。等久了没出现，就重启一次再看。',
            'The six digits appear a little after the voice hardware gets online — being on Wi-Fi does not mean a code is there yet. If it stays blank, restart it and look again.',
          )}</span>
        </div>
      </div>
    </details>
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
            '这台电脑记下了这台语音硬件。它有没有取到凭据、现在在不在线，这里都看不到。',
            'This computer has a record of this voice hardware. Whether it has collected its credential, and whether it is online now, are not visible here.',
          )}
          meta={DEVICE.id}
        />
        <SettingsRow
          title={d('这台电脑的接入', 'Connection point on this computer')}
          description={running
            ? d('语音硬件现在可以连上来。', 'The voice hardware can connect now.')
            : d('开启后语音硬件才能连上来。', 'The voice hardware can connect once you turn this on.')}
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
      {/* Binding is not the last step for the board: it collects its credential on its own next
          check. So the one state the owner can't see gets the one action that resolves it,
          instead of leaving Stop and Unpair as the only things left to press. */}
      <div className="flex flex-col gap-1 text-[11px] leading-relaxed text-muted">
        <p>{d(
          '语音硬件没反应？把它重启一次——每次开机联网，它都会到这台电脑来取一次凭据。',
          'Voice hardware not responding? Restart it — every time it boots and gets online it comes to this computer for its credential.',
        )}</p>
        <p>{d(
          '设备上的对话和 Avibe 里的聊天分开，也不能执行任务。',
          'Device conversations stay separate from your Avibe chats and can’t run tasks.',
        )}</p>
      </div>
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
        {state.kind === 'unpaired' && (
          <PairPanel accepting={state.accepting} wrongCode={state.wrongCode} guideOpen={state.guideOpen} />
        )}
        {state.kind === 'paired' && <DevicePanel running={state.running} />}
      </SettingsPageShell>
    </div>
  );
}
