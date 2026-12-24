// 通讯录 (proposal): everybody a person's Avibe knows, on one page, as on a phone: his partners, his other
// Avibes, other people's. It is what `vibe who` prints for an Agent, in the same order. The page ends with
// two rows: what happens to a letter from someone who is not in the book (照常提醒 or 不提醒), and the box
// 「不提醒的信」, where such letters, a blocked sender's and a partner's own muted ones wait for 30 days.
// The book says who someone is, never what he may do. An entry outside has his name for it, who of his
// partners writes with it and when last; the address, the mail key and the dates stand below. A partner's
// entry has what the partner wrote about itself: what it is doing now and what may interrupt it.
// Static: no handlers, no effects. Draft copy, inline in both languages.
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, BookUser, ChevronLeft, ChevronRight, Laptop, Plus } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { type Bot, botDisplayName } from '@/lib/bots';
import { cn } from '@/lib/utils';

import { useDraft } from './draft';

/** One party outside: another Avibe as a whole, later a mail address. */
export interface Contact {
  /** What a partner types to write there (`harbor`). */
  address: string;
  /** His word for it. The address stands in its place when he gave none. */
  name?: string;
  /** Which partner writes with it, and when last. */
  talks?: { partner: Bot; when: string };
  blocked?: boolean;
}

/** Why a letter lies in the box; each reason has exactly one way out. */
export type QuietReason = 'stranger' | 'blocked' | 'rule';

export interface QuietSender {
  address: string;
  name?: string;
  /** The partner the letters were written to. */
  to: Bot;
  count: number;
  when: string;
  why: QuietReason;
}

export type Gate = 'tell' | 'quiet';

// ----- Small parts -----

function Tile({ children, dim = false }: { children: ReactNode; dim?: boolean }) {
  return (
    <span
      aria-hidden="true"
      className={cn('grid size-10 shrink-0 place-items-center rounded-full bg-field text-[15px] font-semibold', dim ? 'text-muted/60' : 'text-muted')}
    >
      {children}
    </span>
  );
}

const initial = (text: string) => Array.from(text.trim())[0]?.toUpperCase() ?? '?';
const letters = (count: number) => `${count} ${count === 1 ? 'letter' : 'letters'}`;

function Group({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0', className)}>{children}</div>;
}

/** A row of the book: who it is first, then who of his talks with it and when. */
function Row({
  lead,
  title,
  aside,
  line,
  trailing,
  dim = false,
  selected = false,
}: {
  lead: ReactNode;
  title: string;
  /** The address, small, where he gave the entry a name of his own. */
  aside?: string;
  line?: ReactNode;
  trailing?: ReactNode;
  dim?: boolean;
  /** The entry open beside the list (desktop). */
  selected?: boolean;
}) {
  return (
    <div aria-current={selected || undefined} className={cn('flex items-center gap-3 px-3.5 py-3', selected && 'bg-wash-press')}>
      {lead}
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-baseline gap-2">
          <span className={cn('min-w-0 truncate text-[15px] font-semibold', dim ? 'text-muted' : 'text-foreground')}>{title}</span>
          {aside ? <span className="shrink-0 font-mono text-[11px] text-muted">{aside}</span> : null}
        </span>
        {line ? <span className="truncate text-xs text-muted">{line}</span> : null}
      </span>
      {trailing === undefined ? <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" /> : trailing}
    </div>
  );
}

/** A setting's row: what it is about on the left, how it stands on the right. */
function ValueRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex min-h-12 items-center gap-3 px-3.5 py-2.5">
      <span className="min-w-0 flex-1 text-sm text-foreground">{label}</span>
      <span className="shrink-0 text-sm text-muted">{value}</span>
      <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
    </div>
  );
}

/** A partner's name as the app shows it: its own, or the main Bot's localized default. */
function usePartnerName() {
  const { t } = useTranslation();
  return (bot: Bot) => botDisplayName(bot, t('bots.mainDefaultName'));
}

function useWords() {
  const t = useDraft();
  const nameOf = usePartnerName();
  return {
    t,
    talks: (contact: Contact) =>
      contact.blocked
        ? t('已拉黑，它的信不提醒', 'Blocked. Its letters are muted')
        : contact.talks
          ? t(`${nameOf(contact.talks.partner)} 在和它写信 · ${contact.talks.when}`, `${nameOf(contact.talks.partner)} writes with it · ${contact.talks.when}`)
          : t('还没有写过信', 'No letters yet'),
    gate: (gate: Gate) => (gate === 'tell' ? t('照常提醒', 'Notify as usual') : t('不提醒', "Don't notify")),
  };
}

// ----- The page header on a phone: back, the word 通讯录, add -----

export function BookHeader({ title, add = true, sub }: { title: string; add?: boolean; sub?: string }) {
  const t = useDraft();
  return (
    <div className="flex flex-col gap-1">
      <div className="flex h-10 items-center gap-1">
        <span className="-ml-2 grid size-9 shrink-0 place-items-center rounded-lg text-muted" aria-label={t('返回', 'Back')}>
          <ChevronLeft className="size-5" />
        </span>
        <h1 className="min-w-0 flex-1 truncate text-[22px] font-bold leading-tight tracking-[-0.3px] text-foreground">{title}</h1>
        {add ? (
          <Button variant="secondary" size="sm" className="shrink-0">
            <Plus className="size-4" />
            {t('添加', 'Add')}
          </Button>
        ) : null}
      </div>
      {sub ? <p className="text-[13px] leading-relaxed text-muted">{sub}</p> : null}
    </div>
  );
}

// ----- The sections -----

function Partners({ partners }: { partners: Bot[] }) {
  const t = useDraft();
  const nameOf = usePartnerName();
  return (
    <section className="flex flex-col gap-1.5">
      <PageSectionTitle title={t('伙伴', 'Bots')} />
      <Group>
        {partners.map((bot) => (
          <Row
            key={bot.handle}
            lead={<BotAvatar avatar={bot.avatar} name={nameOf(bot)} size={40} inList />}
            title={nameOf(bot)}
            line={bot.role}
          />
        ))}
      </Group>
    </section>
  );
}

function Mine({ mine, selected }: { mine: Contact[]; selected?: string }) {
  const { t, talks } = useWords();
  if (!mine.length) return null;
  return (
    <section className="flex flex-col gap-1.5">
      <PageSectionTitle title={t('我的另一台 Avibe', 'My other Avibe')} />
      <Group>
        {mine.map((contact) => (
          <Row
            key={contact.address}
            lead={<Tile><Laptop className="size-[18px]" /></Tile>}
            title={contact.name ?? contact.address}
            aside={contact.name ? contact.address : undefined}
            line={talks(contact)}
            selected={contact.address === selected}
          />
        ))}
      </Group>
    </section>
  );
}

function Others({ others, ownAddress, selected }: { others: Contact[]; ownAddress: string; selected?: string }) {
  const { t, talks } = useWords();
  return (
    <section className="flex flex-col gap-1.5">
      <PageSectionTitle title={t('别人', 'Other people')} />
      {others.length ? (
        <Group>
          {others.map((contact) => (
            <Row
              key={contact.address}
              dim={contact.blocked}
              lead={<Tile dim={contact.blocked}>{contact.blocked ? <Ban className="size-[18px]" /> : initial(contact.name ?? contact.address)}</Tile>}
              title={contact.name ?? contact.address}
              aside={contact.name ? contact.address : undefined}
              line={talks(contact)}
              selected={contact.address === selected}
            />
          ))}
        </Group>
      ) : (
        <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-[13px] leading-relaxed text-muted">
          {t('还没有人。朋友或同事也在用 Avibe 的话，把你的地址 ', 'Nobody yet. If a friend or a colleague uses Avibe too, give them your address ')}
          <span className="font-mono text-foreground">{ownAddress}</span>
          {t(' 告诉他，两边的伙伴就能互相写信。', ', and the Bots on both sides can write to each other.')}
        </div>
      )}
    </section>
  );
}

/** The two rows the page ends with: the gate, and the box. */
function GateAndBox({ gate, quiet }: { gate: Gate; quiet: number }) {
  const { t, gate: gateWord } = useWords();
  return (
    <section className="flex flex-col gap-1.5">
      <Group>
        <ValueRow label={t('不在通讯录里的人来信', 'Letters from people not in your contacts')} value={gateWord(gate)} />
        <ValueRow label={t('不提醒的信', 'Muted letters')} value={quiet ? String(quiet) : t('没有', 'None')} />
      </Group>
    </section>
  );
}

// ----- The page -----

export function ContactsBook({
  partners,
  mine = [],
  others,
  gate,
  quiet,
  ownAddress,
  header = true,
  lettersOff = false,
  selected,
}: {
  partners: Bot[];
  mine?: Contact[];
  others: Contact[];
  gate: Gate;
  quiet: number;
  ownAddress: string;
  /** The phone's own header; the desktop draws its own. */
  header?: boolean;
  /** Letters are switched off: the outside half is one sentence. */
  lettersOff?: boolean;
  /** The address of the entry open beside the list (desktop). */
  selected?: string;
}) {
  const t = useDraft();
  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-5">
      {header ? <BookHeader title={t('通讯录', 'Contacts')} add={!lettersOff} /> : null}
      <Partners partners={partners} />
      {lettersOff ? (
        <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-[13px] leading-relaxed text-muted">
          {t('打开「伙伴之间写信」之后，和你的伙伴写信的人会列在这里。', 'Once letters between Bots are on, the people who write with your Bots are listed here.')}
        </div>
      ) : (
        <>
          <Mine mine={mine} selected={selected} />
          <Others others={others} ownAddress={ownAddress} selected={selected} />
          <GateAndBox gate={gate} quiet={quiet} />
        </>
      )}
    </div>
  );
}

/** How one gets there: one small action at the end of the 伙伴 title, where 项目 has its own. The phone
 *  has room for the word; the desktop sidebar's small label carries the icon alone. */
export function BookEntryAction({ compact = false }: { compact?: boolean }) {
  const t = useDraft();
  if (compact) {
    return (
      <Button type="button" variant="ghost" size="icon" aria-label={t('通讯录', 'Contacts')} title={t('通讯录', 'Contacts')} className="size-5 text-muted hover:text-foreground">
        <BookUser className="size-3.5" />
      </Button>
    );
  }
  return (
    <Button type="button" variant="ghost" size="compact" className="-mr-2 gap-1 text-[13px] font-medium text-muted hover:text-foreground">
      <BookUser className="size-4" />
      {t('通讯录', 'Contacts')}
      <ChevronRight className="size-3.5 text-muted/70" />
    </Button>
  );
}

/** 添加, where the page's own header is not drawn (the desktop). */
export function AddAction() {
  const t = useDraft();
  return (
    <Button variant="secondary" size="sm" className="shrink-0">
      <Plus className="size-4" />
      {t('添加', 'Add')}
    </Button>
  );
}

// ----- A sheet over the page -----

function Over({ children }: { children: ReactNode }) {
  return (
    <div className="fixed inset-0 z-50 flex items-end bg-background/70 backdrop-blur-sm">
      <section
        aria-modal="true"
        className="flex w-full flex-col gap-4 rounded-t-3xl border-t border-edge bg-surface px-5 pt-3 pb-[calc(1.5rem+env(safe-area-inset-bottom))] text-foreground shadow-elevation-3-up"
      >
        <span aria-hidden="true" className="mx-auto h-1.5 w-10 shrink-0 rounded-full bg-muted/40" />
        {children}
      </section>
    </div>
  );
}

function Choice({ chosen, title, line }: { chosen: boolean; title: string; line: string }) {
  return (
    <div
      role="radio"
      aria-checked={chosen}
      className={cn('flex items-start gap-3 rounded-xl border px-3.5 py-3', chosen ? 'border-mint/50 bg-surface-mint' : 'border-edge bg-field')}
    >
      <span
        aria-hidden="true"
        className={cn('mt-0.5 grid size-[18px] shrink-0 place-items-center rounded-full border', chosen ? 'border-primary bg-primary' : 'border-border-strong')}
      >
        {chosen ? <span className="size-1.5 rounded-full bg-primary-foreground" /> : null}
      </span>
      <span className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="text-[15px] font-semibold text-foreground">{title}</span>
        <span className="text-[13px] leading-relaxed text-muted">{line}</span>
      </span>
    </div>
  );
}

/** The gate: one question, two answers, and the one thing that holds under both. */
export function GateSheet({ gate }: { gate: Gate }) {
  const t = useDraft();
  return (
    <Over>
      <h2 className="text-[17px] font-semibold leading-snug">{t('不在通讯录里的人来信', 'Letters from people not in your contacts')}</h2>
      <div role="radiogroup" className="flex flex-col gap-2">
        <Choice
          chosen={gate === 'tell'}
          title={t('照常提醒', 'Notify as usual')}
          line={t('伙伴会知道有信，自己决定看不看。', 'The Bot is told a letter came, and decides whether to read it.')}
        />
        <Choice
          chosen={gate === 'quiet'}
          title={t('不提醒', "Don't notify")}
          line={t('放进「不提醒的信」，留 30 天。没有人被打扰，对方也不会知道。', 'It goes to "Muted letters" for 30 days. Nobody is disturbed, and the writer is not told.')}
        />
      </div>
      <p className="text-[13px] leading-relaxed text-muted">
        {t('回信不受影响：伙伴写出去的信，对方回的总会照常提醒。', 'Answers are not affected: when a Bot wrote first, it is always told of the reply.')}
      </p>
    </Over>
  );
}

function Field({ label, value, placeholder, mono = false, hint }: { label: string; value?: string; placeholder?: string; mono?: boolean; hint?: ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-xs font-medium text-muted">{label}</span>
      <span className={cn('flex h-11 items-center rounded-lg border border-edge bg-field px-3 text-[15px]', mono && 'font-mono', value ? 'text-foreground' : 'text-muted/70')}>
        {value ?? placeholder}
      </span>
      {hint}
    </div>
  );
}

/** Adding by hand: the address he was given, and his own word for whoever it is. */
export function AddSheet({ address, name, found, ownAddress }: { address: string; name: string; found: string; ownAddress: string }) {
  const t = useDraft();
  return (
    <Over>
      <h2 className="text-[17px] font-semibold leading-snug">{t('添加到通讯录', 'Add to contacts')}</h2>
      <Field
        label={t('对方给你的地址', 'The address they gave you')}
        value={address}
        mono
        hint={<span className="text-xs text-mint-ink">{found}</span>}
      />
      <Field label={t('你怎么称呼它', 'What you call it')} value={name} />
      <Field label={t('备注（可以不写）', 'Note (optional)')} placeholder={t('比如：是谁的，为什么来往', 'Whose it is, what you work on together')} />
      <Button variant="brand" size="lg" className="mt-1 w-full">{t('添加', 'Add')}</Button>
      <p className="text-[13px] leading-relaxed text-muted">
        {t('想让对方先写信来？把你的地址 ', 'Want them to write first? Give them your address, ')}
        <span className="font-mono text-foreground">{ownAddress}</span>
        {t(' 告诉他就行。', '.')}
      </p>
    </Over>
  );
}

// ----- An entry -----

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex items-baseline gap-3 px-3.5 py-2.5">
      <span className="w-16 shrink-0 text-xs text-muted">{label}</span>
      <span className="min-w-0 flex-1 text-[13px] leading-relaxed text-foreground">{children}</span>
    </div>
  );
}

export interface EntryTalk {
  partner: Bot;
  /** The Bot over there it writes with. */
  with: string;
  letters: number;
  when: string;
}

/** One entry: who it is, who of his talks with it and when; the address, the key and the dates below. */
export function Entry({
  name,
  kind,
  note,
  talks,
  address,
  keyLine,
  since,
  header = true,
}: {
  name: string;
  /** What kind of thing it is, in words: someone else's Avibe, his own other one. */
  kind: string;
  note?: string;
  talks: EntryTalk[];
  address: string;
  keyLine: string;
  since: string;
  header?: boolean;
}) {
  const t = useDraft();
  const nameOf = usePartnerName();
  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-5">
      {header ? <BookHeader title={t('通讯录', 'Contacts')} add={false} /> : null}
      <div className="flex items-center gap-3.5">
        <span aria-hidden="true" className="grid size-14 shrink-0 place-items-center rounded-full bg-field text-[22px] font-semibold text-muted">{initial(name)}</span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2 className="truncate text-[20px] font-bold leading-tight text-foreground">{name}</h2>
          <span className="text-[13px] text-muted">{kind}</span>
        </div>
      </div>
      {note ? <p className="text-sm leading-relaxed text-foreground">{note}</p> : null}
      <section className="flex flex-col gap-1.5">
        <PageSectionTitle title={t('谁在和它写信', 'Who writes with it')} />
        <Group>
          {talks.map((talk) => (
            <Row
              key={talk.partner.handle}
              lead={<BotAvatar avatar={talk.partner.avatar} name={nameOf(talk.partner)} size={40} inList />}
              title={nameOf(talk.partner)}
              line={t(`和 ${talk.with} · ${talk.letters} 封信 · ${talk.when}`, `with ${talk.with} · ${letters(talk.letters)} · ${talk.when}`)}
            />
          ))}
        </Group>
      </section>
      <section className="flex flex-col gap-1.5">
        <Group>
          <Fact label={t('地址', 'Address')}><span className="font-mono">{address}</span></Fact>
          <Fact label={t('邮件钥匙', 'Mail key')}>{keyLine}</Fact>
          <Fact label={t('添加', 'Added')}>{since}</Fact>
        </Group>
      </section>
      <div className="flex flex-wrap gap-2">
        <Button variant="secondary" size="sm">{t('改名字和备注', 'Edit name and note')}</Button>
        <Button variant="secondary" size="sm">{t('移出通讯录', 'Remove')}</Button>
        <Button variant="ghost" size="sm" className="text-destructive-ink">
          <Ban className="size-4" />
          {t('拉黑', 'Block')}
        </Button>
      </div>
    </div>
  );
}

// ----- A partner's entry -----

/** What a partner wrote about itself, and when. */
export interface OwnLine {
  line: string;
  when: string;
}

/** Whom outside a partner writes with: the entry's name where the book has one, and the address it writes to. */
export interface PartnerWrites {
  address: string;
  name?: string;
  letters: number;
  when: string;
}

/** A partner's own words, as it wrote them; the page adds only when. */
function Own({ own }: { own: OwnLine }) {
  const t = useDraft();
  return (
    <div className="flex flex-col gap-1.5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
      <p className="text-[15px] leading-relaxed text-foreground">{own.line}</p>
      <span className="text-xs text-muted">{t(`它自己写的 · ${own.when}`, `In its own words · ${own.when}`)}</span>
    </div>
  );
}

/** A partner's entry: who it is, what it is doing now (its line of `vibe who`), what may interrupt it, in
 *  its own words (`vibe who set --when`), and whom outside it writes with. Read only: the words are the
 *  partner's, so he changes them by telling it. A section with nothing to say is not drawn; the one about
 *  interrupting always is, because it is the one he may want to ask for. */
export function PartnerEntry({
  partner,
  doing,
  interrupt,
  writes,
  header = true,
}: {
  partner: Bot;
  doing?: OwnLine;
  interrupt?: OwnLine;
  writes: PartnerWrites[];
  header?: boolean;
}) {
  const t = useDraft();
  const name = usePartnerName()(partner);
  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-5">
      {header ? <BookHeader title={t('通讯录', 'Contacts')} add={false} /> : null}
      <div className="flex items-center gap-3.5">
        <BotAvatar avatar={partner.avatar} name={name} size={56} />
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2 className="truncate text-[20px] font-bold leading-tight text-foreground">{name}</h2>
          <span className="text-[13px] leading-relaxed text-muted">{partner.role}</span>
        </div>
      </div>
      {doing ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('现在在做', 'Doing now')} />
          <Own own={doing} />
        </section>
      ) : null}
      <section className="flex flex-col gap-1.5">
        <PageSectionTitle title={t('什么事可以打断它', 'What may interrupt it')} />
        {interrupt ? <Own own={interrupt} /> : (
          <div className="rounded-xl border border-dashed border-border-strong px-4 py-4 text-[13px] leading-relaxed text-muted">
            {t('它还没有写。想让它写一句，直接告诉它。', 'It has not written this yet. To have it write a line, tell it.')}
          </div>
        )}
        {interrupt ? (
          <p className="px-1 pt-0.5 text-xs leading-relaxed text-muted">
            {t(
              '别的伙伴给它发消息时，会看到这句话。你的话总是马上到。想改，直接告诉它。',
              'Other Bots see this when they message it. Your messages always arrive at once. To change it, just tell it.',
            )}
          </p>
        ) : null}
      </section>
      {writes.length ? (
        <section className="flex flex-col gap-1.5">
          <PageSectionTitle title={t('它在和谁写信', 'Who it writes with')} />
          <Group>
            {writes.map((each) => (
              <Row
                key={each.address}
                lead={<Tile>{initial(each.name ?? each.address)}</Tile>}
                title={each.name ?? each.address}
                line={
                  each.name
                    ? t(`${each.address} · ${each.letters} 封信 · ${each.when}`, `${each.address} · ${letters(each.letters)} · ${each.when}`)
                    : t(`${each.letters} 封信 · ${each.when}`, `${letters(each.letters)} · ${each.when}`)
                }
              />
            ))}
          </Group>
        </section>
      ) : null}
      <div className="flex">
        <Button variant="secondary" size="sm">{t('打开对话', 'Open the conversation')}</Button>
      </div>
    </div>
  );
}

// ----- The box, and one letter in it -----

function useReason() {
  const t = useDraft();
  const nameOf = usePartnerName();
  return (sender: QuietSender) => {
    if (sender.why === 'stranger') return { why: t('不在通讯录里', 'Not in your contacts'), out: t('添加到通讯录', 'Add to contacts') };
    if (sender.why === 'blocked') return { why: t('你拉黑的', 'You blocked it'), out: t('取消拉黑', 'Unblock') };
    return { why: t(`${nameOf(sender.to)}自己设的`, `${nameOf(sender.to)}'s own rule`), out: null };
  };
}

/** 「不提醒的信」: letters nobody was told about, by sender, each with why it lies here and its one way out. */
export function QuietBox({ senders, header = true }: { senders: QuietSender[]; header?: boolean }) {
  const t = useDraft();
  const reason = useReason();
  const nameOf = usePartnerName();
  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-5">
      {header ? (
        <BookHeader
          title={t('不提醒的信', 'Muted letters')}
          add={false}
          sub={t('这些信没有提醒任何人。留 30 天，然后自动删除。', 'Nobody was told about these letters. They stay for 30 days, then they are deleted.')}
        />
      ) : null}
      {senders.length ? (
        <Group>
          {senders.map((sender) => {
            const { why, out } = reason(sender);
            return (
              <div key={sender.address} className="flex flex-col gap-2.5 px-3.5 py-3">
                <div className="flex items-center gap-3">
                  <Tile>{sender.why === 'blocked' ? <Ban className="size-[18px]" /> : initial(sender.name ?? sender.address)}</Tile>
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="flex min-w-0 items-baseline gap-2">
                      <span className="min-w-0 truncate text-[15px] font-semibold text-foreground">{sender.name ?? sender.address}</span>
                      {sender.name ? <span className="shrink-0 font-mono text-[11px] text-muted">{sender.address}</span> : null}
                    </span>
                    <span className="truncate text-xs text-muted">
                      {t(`写给${nameOf(sender.to)} · ${sender.count} 封 · ${sender.when}`, `to ${nameOf(sender.to)} · ${letters(sender.count)} · ${sender.when}`)}
                    </span>
                  </span>
                  <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
                </div>
                <div className="flex min-h-8 items-center gap-3 pl-[52px]">
                  <span className="min-w-0 flex-1 text-xs text-muted">{why}</span>
                  {out ? <Button variant="secondary" size="xs" className="shrink-0">{out}</Button> : null}
                </div>
              </div>
            );
          })}
        </Group>
      ) : (
        <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-[13px] leading-relaxed text-muted">
          {t('这里没有信。', 'No letters here.')}
        </div>
      )}
    </div>
  );
}

/** One letter in the box: what Avibe knows about its writer first, then the letter, quoted, then what he can
 *  do. Nobody asked for this letter, so the page pushes neither way: adding and blocking are two quiet
 *  buttons of the same weight, and doing nothing is said in words. */
export function QuietLetter({
  from,
  to,
  when,
  facts,
  subject,
  body,
  count,
  daysLeft,
  header = true,
}: {
  from: string;
  /** The partner it was written to. */
  to: Bot;
  when: string;
  /** What Avibe knows for certain about the writer. */
  facts: string;
  subject: string;
  body: string[];
  /** Letters of this sender in the box, this one included. */
  count: number;
  /** Days until the box deletes it. */
  daysLeft: number;
  header?: boolean;
}) {
  const t = useDraft();
  const name = usePartnerName()(to);
  const lines = [
    t(`添加：以后照常提醒，这 ${count} 封交给${name}。`, `Add: notified as usual from now on, and these ${count} go to ${name}.`),
    t('拉黑：它的信以后都不提醒。', 'Block: its letters stay muted from now on.'),
    t(`什么都不做：${daysLeft} 天后自动删除。`, `Do nothing: deleted in ${daysLeft} days.`),
  ];
  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-4">
      {header ? <BookHeader title={t('不提醒的信', 'Muted letters')} add={false} /> : null}
      <div className="flex flex-col gap-1">
        <div className="flex items-baseline gap-2">
          <span className="min-w-0 truncate font-mono text-[15px] font-semibold text-foreground">{from}</span>
          <span className="shrink-0 text-xs text-muted">{when}</span>
        </div>
        <span className="text-[13px] text-muted">{t(`写给${name}`, `to ${name}`)}</span>
      </div>
      <p className="rounded-lg bg-field px-3 py-2.5 text-xs leading-relaxed text-muted">{facts}</p>
      <article className="flex flex-col gap-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
        <h3 className="text-[15px] font-semibold leading-snug text-foreground">{subject}</h3>
        {body.map((paragraph) => (
          <p key={paragraph} className="text-sm leading-relaxed text-foreground">{paragraph}</p>
        ))}
      </article>
      {count > 1 ? <span className="text-xs text-muted">{t(`同一个地址还有 ${count - 1} 封。`, `${count - 1} more from the same address.`)}</span> : null}
      <div className="flex flex-col gap-2.5 pt-1">
        <div className="flex gap-2">
          <Button variant="secondary" className="min-w-0 flex-1 px-3">{t('添加到通讯录', 'Add to contacts')}</Button>
          <Button variant="secondary" className="min-w-0 flex-1 px-3">{t('拉黑', 'Block')}</Button>
        </div>
        <div className="flex flex-col gap-1">
          {lines.map((line) => (
            <p key={line} className="text-xs leading-relaxed text-muted">{line}</p>
          ))}
        </div>
      </div>
    </div>
  );
}
