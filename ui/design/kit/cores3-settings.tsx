import { ArrowLeft, BookOpen, ChevronRight, Cpu, Loader2 } from 'lucide-react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { SettingsPageShell } from '@/components/settings/SettingsPageShell';
import { CompactField, CompactSelect, SettingsPanel, SettingsRow } from '@/components/settings/SettingsPrimitives';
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
  | { kind: 'unpaired' }
  | { kind: 'pairing'; secondsLeft: number }
  | { kind: 'unconfirmed'; listening: boolean }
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

/** Installed but nothing paired yet: the one form that pairs this board. */
function PairPanel() {
  const d = useDraft();
  return (
    <SettingsPanel
      title={d('配对设备', 'Pair a device')}
      description={d(
        '在板子的 Wi-Fi 设置页能看到它的 MAC 地址。配对记录只保存在运行 Avibe 的这台电脑上。',
        'The board shows its MAC address in its Wi-Fi setup page. The pairing record is kept only on the computer running Avibe.',
      )}
      descriptionFullWidth
    >
      <SettingsRow
        title={d('设备 MAC 地址', 'Device MAC address')}
        control={<CompactField className="w-full md:w-[190px]" defaultValue={DEVICE.id} aria-label={d('设备 MAC 地址', 'Device MAC address')} />}
      />
      <SettingsRow
        title={d('这台电脑的地址', 'This computer’s address')}
        description={d('板子通过局域网连到这里。', 'The board reaches this computer over your network.')}
        control={(
          <CompactSelect className="w-full md:w-[190px]" defaultValue="lan" aria-label={d('这台电脑的地址', 'This computer’s address')}>
            <option value="lan">{`${HOST}:${PORT}`}</option>
          </CompactSelect>
        )}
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
      <SettingsRow
        title={d('板子以前配过吗', 'Was this board paired before')}
        description={d(
          '配过的话，先在板子上清掉旧凭据——它会带着旧的来连，那样配不上。',
          'If it was, clear its saved credential on the board first — it keeps presenting the old one and cannot pair.',
        )}
        control={(
          <Button asChild variant="secondary" className="min-h-11">
            <a href={GUIDE} target="_blank" rel="noreferrer">
              {d('板子怎么操作', 'Board steps')}
            </a>
          </Button>
        )}
      />
      <div className="flex flex-col gap-3 px-5 py-4">
        <Button variant="brand" className="min-h-11 w-fit">{d('开始配对', 'Pair device')}</Button>
        <p className="text-[11px] leading-relaxed text-muted">
          {d(
            '点下去之后有两分钟，让板子连上这台电脑。',
            'You then have two minutes for the board to reach this computer.',
          )}
        </p>
      </div>
    </SettingsPanel>
  );
}

/** The window is open: what the owner has to do on the board, and how long is left. */
function PairingPanel({ secondsLeft }: { secondsLeft: number }) {
  const d = useDraft();
  const clock = `${Math.floor(secondsLeft / 60)}:${String(secondsLeft % 60).padStart(2, '0')}`;
  return (
    <>
    <SettingsPanel
      title={d('等板子连上来', 'Waiting for the board to connect')}
      description={d(
        '在板子的 Wi-Fi 设置页把 OTA 地址填成下面这个，重新开机，再唤醒它一次——它醒来连上来，这里才算确认。',
        'Set the board’s OTA address to the one below, restart it, then wake it once — it connects when it wakes, and only then is this confirmed.',
      )}
      descriptionFullWidth
    >
      <SettingsRow
        title={d('OTA 地址', 'OTA address')}
        meta={OTA_URL}
        control={<CopyButton value={OTA_URL} label={null} className="min-h-11 min-w-11" aria-label={d('复制 OTA 地址', 'Copy OTA address')} />}
      />
      <div className="flex flex-wrap items-center gap-3 px-5 py-4">
        <span className="inline-flex items-center gap-2 text-sm font-medium text-foreground">
          <Loader2 aria-hidden className="size-4 animate-spin text-mint-ink" />
          {d(`还剩 ${clock}`, `${clock} left`)}
        </span>
        {/* It ends the window, and may or may not end the pairing — so it promises only the window. */}
        <Button variant="secondary" className="min-h-11 ml-auto">{d('结束配对窗口', 'End pairing window')}</Button>
      </div>
    </SettingsPanel>
    <p className="text-[11px] leading-relaxed text-muted">
      {d(
        '板子不会自己联网，开机后要唤醒一次才会连上来。',
        'The board does not connect on its own: wake it once after it restarts.',
      )}
    </p>
    </>
  );
}

/**
 * The window closed and no board authenticated. Nothing here claims failure: the credential may
 * already be on the board, so the pairing stays and the owner is given the two real next moves.
 */
function UnconfirmedPanel({ listening }: { listening: boolean }) {
  const d = useDraft();
  return (
    <>
      <SettingsPanel
        title={d('配对窗口已结束，还没确认连接', 'Pairing window closed — connection not confirmed')}
        description={listening
          ? d(
            '配对记录留着了。板子只要用新凭据连上来就会自己确认——去唤醒它一次，再回来检查。',
            'The pairing is kept. The board confirms itself as soon as it connects with the new credential — wake it once, then check again.',
          )
          : d(
            '配对记录留着了，但这台电脑的接入已经停了，板子现在连不上来。先开启，再去唤醒板子。',
            'The pairing is kept, but this computer stopped accepting connections, so the board cannot reach it. Turn it on first, then wake the board.',
          )}
        descriptionFullWidth
      >
        <SettingsRow
          title={d('这台电脑的接入', 'Connection point on this computer')}
          control={listening
            ? <Badge variant="success">{d('已开启', 'On')}</Badge>
            : <Badge variant="secondary">{d('已停止', 'Off')}</Badge>}
        />
        <SettingsRow
          title={d('OTA 地址', 'OTA address')}
          meta={OTA_URL}
          control={<CopyButton value={OTA_URL} label={null} className="min-h-11 min-w-11" aria-label={d('复制 OTA 地址', 'Copy OTA address')} />}
        />
        {/* Recovery must never require throwing away a credential the board may already hold. */}
        <div className="flex flex-wrap items-center gap-3 px-5 py-4">
          {listening
            ? <Button variant="brand" className="min-h-11">{d('重新检查', 'Check again')}</Button>
            : <Button variant="brand" className="min-h-11">{d('开启', 'Turn on')}</Button>}
          <Button variant="destructive-soft" className="min-h-11 ml-auto">{d('取消配对重来', 'Unpair and start over')}</Button>
        </div>
      </SettingsPanel>
      <p className="text-[11px] leading-relaxed text-muted">
        {d(
          '重来的话，要先在板子上清掉旧凭据，它才肯接受新的。',
          'Starting over means clearing the board’s saved credential first; otherwise it will not accept a new one.',
        )}
      </p>
    </>
  );
}

/** Paired: what this computer holds for the board, and the one switch that matters. */
function DevicePanel({ running }: { running: boolean }) {
  const d = useDraft();
  return (
    <>
      <SettingsPanel title={d('已配对的设备', 'Paired device')}>
        <SettingsRow title={DEVICE.name} meta={DEVICE.id} />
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
          '板子本身是否醒着，这里看不到。设备上的对话和 Avibe 里的聊天分开，也不能执行任务。',
          'Whether the board itself is awake is not visible here. Device conversations stay separate from your Avibe chats and can’t run tasks.',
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
        {state.kind === 'unpaired' && <PairPanel />}
        {state.kind === 'pairing' && <PairingPanel secondsLeft={state.secondsLeft} />}
        {state.kind === 'unconfirmed' && <UnconfirmedPanel listening={state.listening} />}
        {state.kind === 'paired' && <DevicePanel running={state.running} />}
      </SettingsPageShell>
    </div>
  );
}
