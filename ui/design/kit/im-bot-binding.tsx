// Approved by the owner 2026-12-16 (「IM 选 A」, frames shown 11:11): bind an IM room (a group, a Telegram topic, a bound DM user) to a Bot instead of an Agent.
// The shipped groups and direct-message pages draw each room as a card whose body is RoutingConfigPanel;
// this kit draws the same card with the proposed body. Props only; draft copy inline (zh).
import clsx from 'clsx';
import { Bot as BotIcon, Check, ChevronDown, ChevronUp, FolderOpen, Globe, Info, Lock, RefreshCw } from 'lucide-react';
import type { ReactNode } from 'react';

import { ToggleSwitch } from '@/components/settings/SettingsPrimitives';
import { Button } from '@/components/ui/button';
import { BotAvatar } from '@/components/ui/bot-avatar';
import { Input } from '@/components/ui/input';
import { SearchBox } from '@/components/ui/search-box';
import { PlatformIcon } from '@/components/visual';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';

export type BindBot = { handle: string; name: string; role: string; avatar: BotAvatarSpec | null };

const label = 'text-xs font-medium uppercase text-muted';

/** 绑定到: two exclusive targets, a Bot first, then an Agent; no 推荐 mark (owner, 12-16). */
function TargetSwitch({ target, readOnly, botLocked }: { target: 'bot' | 'agent'; readOnly?: boolean; botLocked?: boolean }) {
  return (
    <div className={clsx('inline-flex rounded-lg border border-edge bg-field p-0.5', readOnly && 'opacity-60')}>
      {(['bot', 'agent'] as const).map((each) => (
        <span
          key={each}
          className={clsx(
            'inline-flex items-center gap-1.5 rounded-md px-3 py-1 text-[12px] font-medium',
            target === each ? 'bg-surface text-foreground shadow-elevation-1' : 'text-muted',
            each === 'bot' && botLocked && 'opacity-60',
          )}
        >
          {each === 'bot' && botLocked && <Lock size={11} />}
          {each === 'bot' ? '伙伴' : 'Agent'}
        </span>
      ))}
    </div>
  );
}

/** The owner's choice (12-16, 「IM 选 A」): what the Bot does for the other people in a room. */
export const CLAUSE_A = '对其他人，它会帮忙，但不替他们用你的凭据，也不说你在别处讲过的话。';

/** A bound DM user's sentence: one person, so whether that person counts as you, without a pronoun. */
export function dmSentence(user: string, bot: string, admin: boolean) {
  return admin
    ? `${user} 的私聊会进${bot}的同一个对话；这位管理员会被当作你本人。`
    : `${user} 的私聊会进${bot}的同一个对话；它会帮这位用户，但不替对方用你的凭据，也不说你在别处讲过的话。`;
}

/** The sentence at the binding, true under the room's own switches: who reaches the Bot, then who counts as you. */
export function bindSentence(o: { length: 's' | 'm'; bot: string; place?: string; bind: boolean; mention: boolean }) {
  const { length, bot, place = '这个群', bind, mention } = o;
  if (length === 's') {
    const who = bind ? '绑定用户' : '任何人';
    return mention ? `${who} @ ${bot}的话都进它的同一个对话；管理员被当作你。` : `${who}的话都进${bot}的同一个对话；管理员被当作你。`;
  }
  const who = bind ? `绑定用户在${place}里` : `${place}里任何人`;
  return mention
    ? `${who} @ ${bot}的话，都进它的同一个对话；标为管理员的用户会被当作你本人。`
    : `${who}说的话，都进${bot}的同一个对话；标为管理员的用户会被当作你本人。`;
}

/** The closed Bot picker: the chosen Bot's face, name and role, or the prompt to choose one. */
function BotTrigger({ bot, unavailable, readOnly, open }: { bot: BindBot | null; unavailable?: boolean; readOnly?: boolean; open?: boolean }) {
  return (
    <div
      className={clsx(
        'flex h-11 w-full items-center gap-2.5 rounded-lg border px-3',
        readOnly ? 'border-edge bg-field' : unavailable ? 'border-gold/50 bg-gold-soft/30' : open ? 'border-mint/60 bg-surface' : 'border-mint/30 bg-surface',
      )}
    >
      {bot ? (
        <>
          <span className={clsx(unavailable && 'opacity-50')}><BotAvatar avatar={bot.avatar} name={bot.name} size={26} /></span>
          <span className={clsx('truncate text-[13px] font-medium', unavailable ? 'text-muted line-through' : 'text-foreground')}>{bot.name}</span>
          {unavailable ? (
            <span className="shrink-0 rounded-full border border-gold/40 bg-gold-soft px-2 py-0.5 text-[11px] font-medium text-gold-ink">已归档</span>
          ) : (
            <span className="truncate text-[12px] text-muted">{bot.role}</span>
          )}
        </>
      ) : (
        <span className="text-[13px] text-muted">选一个伙伴</span>
      )}
      <span className="flex-1" />
      {!readOnly && <ChevronDown size={14} className="shrink-0 text-muted" />}
    </div>
  );
}

/** The open Bot list: the user's Bots; an archived one is not offered. */
function BotMenu({ bots, chosen }: { bots: BindBot[]; chosen?: string | null }) {
  return (
    <div className="absolute left-0 top-[calc(100%+6px)] z-20 w-full rounded-xl border border-edge bg-popover p-1.5 shadow-elevation-2">
      {bots.map((each) => (
        <div key={each.handle} className={clsx('flex items-center gap-2.5 rounded-lg px-2.5 py-2', chosen === each.handle && 'bg-mint-soft')}>
          <BotAvatar avatar={each.avatar} name={each.name} size={28} inList />
          <span className="min-w-0 flex-1">
            <span className="block truncate text-[13px] font-medium text-foreground">{each.name}</span>
            <span className="block truncate text-[11px] text-muted">{each.role}</span>
          </span>
          {chosen === each.handle && <Check size={14} className="text-mint-ink" />}
        </div>
      ))}
    </div>
  );
}

/** The shipped Agent trigger's look, for the Agent side of the switch (the shipped picker is unchanged). */
function AgentTrigger({ agent }: { agent: string }) {
  return (
    <div className="flex h-11 w-full items-center gap-2.5 rounded-lg border border-mint/30 bg-surface px-3">
      <span className="rounded-md border border-cyan/30 bg-cyan-soft/40 px-1.5 py-0.5 font-mono text-[10px] font-bold text-cyan-ink">VIBEY</span>
      <span className="text-[13px] font-medium text-foreground">{agent}</span>
      <span className="flex-1" />
      <ChevronDown size={14} className="text-muted" />
    </div>
  );
}

export type BindPanelProps = {
  target: 'bot' | 'agent';
  bot?: BindBot | null;
  bots?: BindBot[];
  menuOpen?: boolean;
  unavailable?: boolean;
  readOnly?: boolean;
  /** A member who is not the owner: an Agent room stays editable with the 伙伴 side locked; a Bot room is locked whole. */
  member?: boolean;
  /** The sentence's length (it follows 仅绑定用户 and 需要 @提及); clause A follows it in a room. */
  length?: 's' | 'm';
  place?: string;
  /** Groups and topics show 需要 @提及 and 仅绑定用户; a DM user has neither. */
  room?: boolean;
  requireMention?: boolean;
  requireBind?: boolean;
  /** 仅绑定用户 was just turned on by this binding. */
  bindTurnedOn?: boolean;
  sentence?: ReactNode;
  agent?: string;
  cwd?: string;
  className?: string;
  /** On a phone, the settings under the choice are rows: name on the left, value or switch on the right. */
  phone?: boolean;
};

/** The room's settings, choice first: 绑定到 伙伴 | Agent, then who may talk and where it works. */
export function BindPanel({
  target, bot = null, bots = [], menuOpen, unavailable, readOnly: lockedProp, member, length, place, room = true, requireMention = true, requireBind,
  bindTurnedOn, sentence, agent = 'vibey', cwd = '/Users/demo/dev/avibe-bot-backend', className = 'border-t border-border/60 px-5 py-4', phone,
}: BindPanelProps) {
  const isBot = target === 'bot';
  const readOnly = lockedProp || (member && isBot);
  const botLocked = member && !isBot;
  const line = sentence ?? (isBot && bot && length
    ? bindSentence({ length, bot: bot.name, place, bind: !!requireBind, mention: requireMention }) + (room ? CLAUSE_A : '')
    : null);
  const phoneRow = (name: string, value: ReactNode, note?: ReactNode) => (
    <div className="py-3">
      <div className="flex items-center justify-between gap-3"><span className="text-[13px] text-foreground">{name}</span>{value}</div>
      {note}
    </div>
  );
  return (
    <div className={clsx('space-y-5', className)}>
      {/* 绑定到 */}
      <div className="space-y-1.5">
        <div className="flex items-center gap-3">
          <label className={clsx(label, 'flex items-center gap-1.5')}><BotIcon size={12} />绑定到</label>
          <TargetSwitch target={target} readOnly={readOnly} botLocked={botLocked} />
          {(readOnly || botLocked) && (
            <span className="inline-flex items-center gap-1 text-[12px] text-muted">{!botLocked && <Lock size={12} />}{botLocked ? "绑定伙伴只有所有者能改" : "只有所有者能改"}</span>
          )}
        </div>
        <div className="grid grid-cols-1 items-start gap-x-6 gap-y-2 md:grid-cols-[minmax(0,40%)_1fr]">
          <div className="relative">
            {isBot ? <BotTrigger bot={bot} unavailable={unavailable} readOnly={readOnly} open={menuOpen} /> : <AgentTrigger agent={agent} />}
            {isBot && menuOpen && <BotMenu bots={bots} chosen={bot?.handle} />}
          </div>
          {isBot && unavailable ? (
            <p className="flex gap-2 pt-1.5 text-[12.5px] leading-relaxed text-gold-ink">
              <Info size={14} className="mt-0.5 shrink-0" />
              <span>这个伙伴已归档，这里的消息不会送达。{readOnly ? '' : '换一个伙伴，或改回 Agent。'}</span>
            </p>
          ) : isBot && line ? (
            <p className="flex gap-2 pt-1.5 text-[12.5px] leading-relaxed text-foreground/80">
              <Info size={14} className="mt-0.5 shrink-0 text-gold-ink" />
              <span>{line}</span>
            </p>
          ) : null}
        </div>
      </div>

      {phone && isBot && (
        <div className="divide-y divide-border/60 border-t border-border/60">
          {phoneRow('工作目录', <span className="text-[13px] text-muted">跟随伙伴</span>)}
          {room && phoneRow('需要 @提及', <ToggleSwitch enabled={requireMention} disabled={readOnly} onClick={() => {}} />)}
          {room && phoneRow('仅绑定用户', <ToggleSwitch enabled={!!requireBind} disabled={readOnly || member} onClick={() => {}} />,
            bindTurnedOn && <div className="pt-1 text-[12px] text-mint-ink">绑定伙伴时已打开，可以关</div>)}
        </div>
      )}

      {/* Working directory, then who may talk (groups and topics) */}
      {!(phone && isBot) && <div className={clsx('grid grid-cols-1 gap-3', room ? 'md:grid-cols-3' : 'md:grid-cols-1')}>
        <div className={clsx('space-y-1', !room && 'md:max-w-[40%]')}>
          <label className={label}>工作目录</label>
          {isBot ? (
            <div className="flex h-9 items-center text-[13px] text-muted">跟随伙伴</div>
          ) : (
            <div className="flex gap-1.5">
              <Input readOnly value={cwd} className="flex-1 font-mono text-[12px]" />
              <span className="shrink-0 rounded-lg border border-edge bg-field px-2 py-2 text-muted"><FolderOpen size={14} /></span>
            </div>
          )}
        </div>
        {room && (
          <div className="space-y-1">
            <label className={label}>需要 @提及</label>
            <div className="flex h-9 items-center"><ToggleSwitch enabled={requireMention} disabled={readOnly} onClick={() => {}} /></div>
          </div>
        )}
        {room && (
          <div className="space-y-1">
            <label className={label}>仅绑定用户</label>
            <div className="flex h-9 items-center gap-2.5">
              <ToggleSwitch enabled={!!requireBind} disabled={readOnly || member} onClick={() => {}} />
              {bindTurnedOn && <span className="text-[12px] text-mint-ink">绑定伙伴时已打开，可以关</span>}
            </div>
          </div>
        )}
      </div>}

      {/* What the room is shown: an Agent's own setting; a Bot sends only what it writes to the room. */}
      {!isBot && (
        <div className="space-y-2">
          <div className={label}>显示的消息类型</div>
          <div className="flex gap-2">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-mint/40 bg-mint/15 px-3 py-1 text-[12px] font-medium text-mint-ink"><span className="size-1.5 rounded-full bg-mint shadow-glow-dot-mint" />喃喃自语</span>
            <span className="inline-flex items-center gap-1.5 rounded-full border border-edge bg-field px-3 py-1 text-[12px] font-medium text-muted"><span className="size-1.5 rounded-full bg-muted/50" />工具调用</span>
          </div>
        </div>
      )}
    </div>
  );
}

/** A room's line in the collapsed card: its route, then its ID. */
export const botMeta = (bot: BindBot, unavailable?: boolean) => (
  <span className="inline-flex items-center gap-1.5">
    <BotAvatar avatar={bot.avatar} name={bot.name} size={14} />
    <span className={clsx(unavailable && 'text-gold-ink')}>{bot.name}{unavailable ? '（已归档）' : ''}</span>
  </span>
);

export type GroupRow = {
  id: string;
  name: string;
  platform: 'slack' | 'discord' | 'telegram';
  enabled: boolean;
  meta?: ReactNode;
  body?: ReactNode;
};

const platformBox: Record<GroupRow['platform'], string> = {
  slack: 'border-violet/30 bg-violet-soft/40',
  discord: 'border-violet/40 bg-violet-soft/60',
  telegram: 'border-cyan/40 bg-cyan-soft/50',
};

/** One group's card as the shipped groups page draws it, with an optional open body. */
export function GroupCard({ row }: { row: GroupRow }) {
  const expanded = Boolean(row.body);
  return (
    <div className={clsx('rounded-xl border', expanded ? 'border-mint/30 bg-surface-2/70' : 'border-edge bg-surface shadow-elevation-0')}>
      <div className="flex w-full items-center gap-3.5 px-5 py-3.5">
        <ToggleSwitch enabled={row.enabled} onClick={() => {}} />
        <span className={clsx('flex size-[34px] shrink-0 items-center justify-center rounded-md border', platformBox[row.platform])}>
          <PlatformIcon platform={row.platform} size={18} />
        </span>
        <span className="min-w-0 flex-1">
          <span className="block truncate font-mono text-[13px] font-semibold text-foreground">{row.name}</span>
          <span className="flex items-center gap-1 truncate text-[11px] text-muted">
            {row.enabled && row.meta ? <>{row.meta}<span>· ID: {row.id}</span></> : `ID: ${row.id}`}
          </span>
        </span>
        <span className={clsx('inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-[11px] font-medium', row.enabled ? 'border-mint/40 bg-mint-soft text-mint-ink' : 'border-edge bg-field text-muted')}>
          <span className={clsx('size-1.5 rounded-full', row.enabled ? 'bg-mint shadow-glow-dot-mint' : 'bg-muted')} />
          {row.enabled ? '已启用' : '已禁用'}
        </span>
        {expanded ? <ChevronUp size={18} className="text-muted" /> : <ChevronDown size={18} className="text-muted" />}
      </div>
      {row.body}
    </div>
  );
}

/** The groups page as it ships around its cards: title, search, rescan, platform tabs, counts. */
export function GroupsPage({ rows, phone }: { rows: GroupRow[]; phone?: boolean }) {
  const tabs: [string, ReactNode, number][] = [
    ['全部群组', <Globe size={16} className="text-mint-ink" />, 4],
    ['Slack', <PlatformIcon platform="slack" size={16} />, 2],
    ['Discord', <PlatformIcon platform="discord" size={16} />, 1],
    ['Telegram', <PlatformIcon platform="telegram" size={16} />, 1],
  ];
  return (
    <div className="mx-auto flex max-w-6xl flex-col gap-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-col gap-1.5">
          <h1 className="text-[28px] font-bold leading-tight tracking-[-0.4px] text-foreground">群组设置</h1>
          <p className="text-[14px] leading-[1.55] text-muted">启用群组并配置每个群组的路由</p>
        </div>
        {!phone && (
          <div className="flex items-center gap-2">
            <SearchBox value="" onValueChange={() => {}} placeholder="搜索群组..." className="w-[240px]" />
            <Button type="button" variant="secondary" size="sm"><RefreshCw size={14} />重新扫描</Button>
          </div>
        )}
      </div>
      <div className="flex items-end gap-1 overflow-x-auto border-b border-border">
        {tabs.map(([name, icon, count], index) => (
          <span key={name} className={clsx('-mb-px flex shrink-0 items-center gap-2 border-b-2 px-3 pb-2.5 pt-2 text-[13px] font-medium', index === 0 ? 'border-mint text-foreground' : 'border-transparent text-muted')}>
            {icon}<span>{name}</span>
            <span className={clsx('rounded-full px-1.5 py-0.5 font-mono text-[10px]', index === 0 ? 'bg-mint-soft text-mint-ink' : 'bg-foreground/[0.06] text-muted')}>{count}</span>
          </span>
        ))}
      </div>
      <div className="text-[13px] text-muted">全部群组 · 4 已启用 · 6 已发现</div>
      <div className="space-y-3">{rows.map((row) => <GroupCard key={row.id} row={row} />)}</div>
    </div>
  );
}

export type UserRow = { id: string; name: string; initials: string; platform: 'slack' | 'discord' | 'telegram'; admin?: boolean; meta: ReactNode; body?: ReactNode };

/** The direct-messages page's list as it ships (the bind-code card above it is unchanged and left out). */
export function UsersPage({ rows }: { rows: UserRow[] }) {
  return (
    <div className="mx-auto flex max-w-6xl flex-col gap-5">
      <div className="flex flex-col gap-1.5">
        <h1 className="text-[28px] font-bold leading-tight tracking-[-0.4px] text-foreground">私聊</h1>
        <p className="text-[14px] leading-[1.55] text-muted">来自各 IM 平台的已绑定用户 · 单独路由 &amp; 管理员权限。</p>
      </div>
      <div className="flex items-center gap-2 px-1 py-2">
        <span className="text-[15px] font-semibold text-foreground">全部用户</span>
        <span className="rounded-full bg-foreground/[0.08] px-1.5 py-0.5 font-mono text-[11px] font-bold text-muted">{rows.length}</span>
      </div>
      <div className="space-y-3">
        {rows.map((row) => (
          <div key={row.id} className={clsx('rounded-xl border', row.body ? 'border-mint/30 bg-surface-2/70' : 'border-edge bg-surface shadow-elevation-0')}>
            <div className="flex items-center gap-3.5 px-5 py-3.5">
              <ToggleSwitch enabled onClick={() => {}} />
              <span className="relative shrink-0">
                <span className="flex size-[40px] items-center justify-center rounded-full border border-gold/30 bg-gold-soft/40 font-mono text-[13px] font-bold text-gold-ink">{row.initials}</span>
                <span className="absolute -bottom-1 -right-1 flex size-[20px] items-center justify-center rounded-full border border-edge bg-background"><PlatformIcon platform={row.platform} size={13} /></span>
              </span>
              <span className="min-w-0 flex-1">
                <span className="block truncate text-[13px] font-semibold text-foreground">{row.name}</span>
                <span className="flex items-center gap-1 truncate font-mono text-[11px] text-muted">{row.meta}<span>· {row.id}</span></span>
              </span>
              <span className={clsx('inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-semibold', row.admin ? 'border-gold/40 bg-gold-soft text-gold-ink' : 'border-edge bg-field text-muted')}>
                {row.admin ? '管理员' : '用户'}
              </span>
              {row.body ? <ChevronUp size={18} className="text-muted" /> : <ChevronDown size={18} className="text-muted" />}
            </div>
            {row.body}
          </div>
        ))}
      </div>
    </div>
  );
}
