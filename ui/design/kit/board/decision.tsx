// The decision card: a small form that carries its own background. Two densities.
//   DecisionRow   compact: one line in a list; a single small question is answered right there.
//   DecisionSheet full: the background for someone who has not read the thread, a place to ask a follow-up
//                 without leaving, the questions (one, several, written, approve), and the submit.
// A desktop lays the sheet out in two panes (understand | decide); a phone folds it into one column and
// opens one part at a time. Props only: every state a frame shows is a prop.
import { ArrowRight, ArrowUp, Check, ChevronDown, ChevronRight, CornerDownRight, FileText, Fingerprint, GitPullRequest, Images, KeyRound, Mic, PencilLine, Quote, X } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { BotFace } from '@/components/workbench/bots/BotFace';

import { type Attachment, bots, type Decision, type Option, type Question } from './cases';
import { Hold, Signature, TypeGlyph } from './marks';

/** A question's answer: an option id, several, or the reader's own words. */
export type Answer = string | string[] | { own: string; voice?: string };
export type Answers = Record<string, Answer | undefined>;

export interface SheetView {
  answers?: Answers;
  /** Phone: which part is open: the background, or one question's id. */
  open?: 'brief' | string | null;
  /** The follow-up on the card. */
  ask?: { q: string; a?: string; /** The Session is in the middle of a step. */ busy?: boolean } | null;
  /** A chosen wording the reader is rewriting, by question id. */
  rewrite?: Record<string, { text: string; added?: string }>;
  /** A question being answered in the reader's own words, by voice. */
  speaking?: string;
  /** The Passkey prompt is up. */
  passkey?: 'pending';
}

export interface Shot {
  src: string;
  label: string;
  /** Which part of the screenshot its small frame keeps: the top of the page (the default), its middle, or its bottom. */
  crop?: 'top' | 'middle' | 'bottom';
}
const CROP = { top: 'object-top', middle: 'object-center', bottom: 'object-bottom' };

const answered = (question: Question, answers: Answers) => {
  const value = answers[question.id];
  if (value === undefined) return false;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === 'string') return value.length > 0;
  return value.own.length > 0;
};
const doneCount = (decision: Decision, answers: Answers) => decision.questions.filter((q) => answered(q, answers)).length;
const missing = (decision: Decision, answers: Answers) => decision.questions.filter((q) => !q.optional && !answered(q, answers)).length;

/** What was chosen, in a few words, for a collapsed question or the "已定" line. */
function answerText(question: Question, answers: Answers, rewritten = false): string {
  const value = answers[question.id];
  if (value === undefined) return '';
  if (typeof value === 'object' && !Array.isArray(value)) return `「${value.own}」`;
  const ids = Array.isArray(value) ? value : [value];
  if (question.type === 'text') return ids.join('');
  const labels = ids.map((id) => {
    const option = question.options?.find((o) => o.id === id);
    return option?.short ?? option?.label ?? id;
  });
  return labels.join('、') + (rewritten ? '（你改过）' : '');
}

// ---- pieces ---------------------------------------------------------------------------------------------

function Who({ decision, size = 22 }: { decision: Decision; size?: number }) {
  const bot = bots[decision.by];
  return (
    <span className="flex min-w-0 items-center gap-2 text-scope-body text-muted">
      <BotFace avatar={bot.avatar} name={bot.display_name} size={size} />
      <span className="shrink-0 font-semibold text-foreground">{bot.display_name}</span>
      {decision.chain?.map((name) => (
        <span key={name} className="flex min-w-0 items-center gap-1">
          <ChevronRight className="size-3 shrink-0" />
          <span className="truncate">{name}</span>
        </span>
      ))}
      {decision.source && <span className="hidden truncate md:inline">· {decision.source}</span>}
    </span>
  );
}

function Para({ label, children, lead = false, aside }: { label: string; children: React.ReactNode; lead?: boolean; aside?: React.ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <span className="flex items-center justify-between gap-3 text-scope-meta font-medium text-muted">
        {label}
        {aside}
      </span>
      <div className={clsx('flex flex-col gap-1.5 text-foreground', lead ? 'text-scope-lead leading-relaxed' : 'text-scope-row leading-relaxed')}>{children}</div>
    </div>
  );
}

const sentences = (text: string) => text.split(/(?<=。)/).filter(Boolean);

/** The way back to the passage in the chat where this was asked. */
function Origin() {
  return (
    <span className="inline-flex shrink-0 items-center gap-1 text-scope-meta font-medium text-cyan-ink">
      <Quote className="size-3" />
      看原文
      <ChevronRight className="size-3" />
    </span>
  );
}

/** The three lines written for someone who has not read the thread. */
export function Brief({ decision, split = false }: { decision: Decision; split?: boolean }) {
  return (
    <div className="flex flex-col gap-4">
      <Para label="现在" lead aside={<Origin />}>
        {sentences(decision.now).map((line) => (
          <p key={line}>{line}</p>
        ))}
      </Para>
      <div className={clsx('grid gap-4', split && 'grid-cols-5 gap-6')}>
        <div className={clsx(split && 'col-span-3')}>
          <Para label="为什么要你定">
            <p>{decision.why}</p>
          </Para>
        </div>
        <div className={clsx(split && 'col-span-2')}>
          <Para label="不定会怎样">
            <p>{decision.ifNot}</p>
          </Para>
        </div>
      </div>
    </div>
  );
}

const ATTACH_ICON = { pr: GitPullRequest, doc: FileText, shots: Images, vault: KeyRound };

/** What the asker attached, as small pieces that open: a PR, a document, screenshots. */
export function Attachments({ items, shots = [], more, large = false }: { items: Attachment[]; shots?: Shot[]; more?: number; large?: boolean }) {
  const files = items.filter((item) => item.kind !== 'shots' || shots.length === 0);
  return (
    <div className="flex flex-col gap-2.5">
      <div className="flex flex-wrap gap-2">
        {files.map((item) => {
          const Icon = ATTACH_ICON[item.kind];
          return (
            <span key={item.label} className="flex items-center gap-2.5 rounded-xl border border-edge bg-surface px-3 py-2 shadow-elevation-0">
              <Icon className="size-4 shrink-0 text-muted" />
              <span className="flex flex-col">
                <span className="text-scope-sentence font-semibold leading-tight text-foreground">{item.label}</span>
                {item.note && <span className="text-scope-meta leading-tight text-muted">{item.note}</span>}
              </span>
            </span>
          );
        })}
      </div>
      {shots.length > 0 && (
        <div className={clsx('flex gap-2', !large && 'overflow-hidden')}>
          {shots.map((shot) => (
            <figure key={shot.label} className="flex shrink-0 flex-col gap-1">
              <span className={clsx('block overflow-hidden rounded-lg border border-edge bg-surface-3 shadow-elevation-0', large ? 'h-20 w-32' : 'h-16 w-24')}>
                <img src={shot.src} alt="" className={clsx('size-full object-cover', CROP[shot.crop ?? 'top'])} />
              </span>
              <figcaption className="text-scope-meta text-muted">{shot.label}</figcaption>
            </figure>
          ))}
          {more ? (
            <span className={clsx('grid shrink-0 place-items-center rounded-lg border border-dashed border-border-strong text-scope-body font-medium text-muted', large ? 'h-20 w-16' : 'h-16 w-14')}>
              +{more}
            </span>
          ) : null}
        </div>
      )}
    </div>
  );
}

/** 「问它一句」: the card's own room with the Session that asked. The question goes to the Session itself and
 *  it answers when it can; the answer shows here (and as one folded record in its chat). */
export function FollowUp({ decision, ask, presets }: { decision: Decision; ask?: SheetView['ask']; presets: string[] }) {
  const bot = bots[decision.by];
  return (
    <div className="flex flex-col gap-3">
      <span className="text-scope-row font-semibold text-foreground">问它一句</span>
      {ask && (
        <div className="flex flex-col gap-2.5">
          <p className="flex items-start gap-2.5 text-scope-row font-semibold leading-relaxed text-foreground">
            <span className="grid size-5 shrink-0 place-items-center rounded-full bg-field text-scope-badge font-semibold text-muted">你</span>
            {ask.q}
          </p>
          <div className="flex items-start gap-2.5">
            <BotFace avatar={bot.avatar} name={bot.display_name} size={20} />
            {ask.a ? (
              <p className="min-w-0 text-scope-row leading-relaxed text-foreground">{ask.a}</p>
            ) : (
              <span className="flex h-5 items-center gap-2 text-scope-body text-muted">
                <Check className="size-3.5 text-mint-ink" strokeWidth={2.6} />
                已送达
                {ask.busy && <span>· 它忙完这一步就答</span>}
              </span>
            )}
          </div>
        </div>
      )}
      {!ask && (
        <div className="flex flex-wrap gap-2">
          {presets.map((text) => (
            <span key={text} className="rounded-full border border-edge bg-surface px-3 py-1.5 text-scope-sentence text-foreground shadow-elevation-0">
              {text}
            </span>
          ))}
        </div>
      )}
      <div data-ask-input className="flex items-center gap-2 rounded-xl border border-edge bg-field py-1.5 pl-3.5 pr-1.5">
        <span className="flex-1 text-scope-row text-muted">{ask ? '接着问…' : '问一句…'}</span>
        <span className="grid size-8 place-items-center rounded-lg text-muted">
          <Mic className="size-4" />
        </span>
        <span className="grid size-8 place-items-center rounded-lg bg-foreground/10 text-muted">
          <ArrowUp className="size-4" />
        </span>
      </div>
    </div>
  );
}

/** The control an option is picked with: the question's own shape, larger. */
function Pick({ many, on }: { many: boolean; on: boolean }) {
  return (
    <span
      className={clsx(
        'mt-0.5 grid size-4.5 shrink-0 place-items-center border-2 transition-colors',
        many ? 'rounded-md' : 'rounded-full',
        on ? 'border-mint bg-mint text-primary-foreground' : 'border-border-strong bg-surface',
      )}
    >
      {on && (many ? <Check className="size-3" strokeWidth={3.5} /> : <span className="size-1.5 rounded-full bg-primary-foreground" />)}
    </span>
  );
}

function OptionRow({ option, many, on, rewrite, rewritable }: { option: Option; many: boolean; on: boolean; rewrite?: { text: string; added?: string }; rewritable?: boolean }) {
  return (
    <div className={clsx('flex items-start gap-3 rounded-xl px-3 py-2.5', on && 'bg-mint/7 ring-1 ring-inset ring-mint/30')}>
      <Pick many={many} on={on} />
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="text-scope-lead font-medium leading-snug text-foreground">{option.label}</span>
        {option.then && (
          <span className="flex gap-1.5 text-scope-sentence leading-relaxed text-muted">
            <CornerDownRight className="mt-0.5 size-3 shrink-0" />
            {option.then}
          </span>
        )}
        {option.quote &&
          (on && rewrite ? (
            <div className="mt-1 flex flex-col gap-1.5">
              <p className="rounded-lg border border-mint/40 bg-surface px-3 py-2 text-scope-row leading-relaxed text-foreground shadow-elevation-0">
                {rewrite.text}
                {rewrite.added && <span className="rounded-sm bg-mint/16 text-foreground">{rewrite.added}</span>}
                <span className="ml-px inline-block h-4 w-px translate-y-0.5 bg-mint" />
              </p>
              <span className="flex items-center gap-3 text-scope-meta text-muted">
                你加了一句
                <span className="font-medium text-cyan-ink">恢复原文</span>
              </span>
            </div>
          ) : (
            <div className="mt-1 flex flex-col gap-1.5">
              <p className={clsx('rounded-lg px-3 py-2 text-scope-row leading-relaxed', on ? 'border border-mint/40 bg-surface text-foreground shadow-elevation-0' : 'bg-field text-foreground/80')}>{option.quote}</p>
              {on && rewritable && (
                <span className="inline-flex w-fit items-center gap-1 text-scope-meta font-medium text-cyan-ink">
                  <PencilLine className="size-3" />
                  改几个字
                </span>
              )}
            </div>
          ))}
      </div>
    </div>
  );
}

/** Answer in the reader's own words, typed or spoken, in place of picking. */
function OwnWords({ speaking, value }: { speaking?: boolean; value?: { own: string; voice?: string } }) {
  if (!speaking && !value) {
    return (
      <span className="flex items-center gap-2 px-3 py-2 text-scope-sentence text-muted">
        <Mic className="size-3.5" />
        用自己的话说
      </span>
    );
  }
  return (
    <div className="flex items-start gap-3 rounded-xl bg-mint/7 px-3 py-2.5 ring-1 ring-inset ring-mint/30">
      <span className="mt-0.5 grid size-4.5 shrink-0 place-items-center rounded-full bg-mint text-primary-foreground">
        <Mic className="size-3" />
      </span>
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="text-scope-lead font-medium leading-snug text-foreground">{value?.own}</span>
        <span className="flex items-center gap-2 text-scope-meta text-muted">
          {value?.voice && (
            <span className="flex items-center gap-1">
              <span className="flex items-end gap-px">
                {['h-1', 'h-2', 'h-1.5', 'h-2.5', 'h-1', 'h-2'].map((height, i) => (
                  <span key={i} className={clsx('w-0.5 rounded-full bg-mint', height)} />
                ))}
              </span>
              {value.voice}
            </span>
          )}
          用你的原话交给它
        </span>
      </div>
    </div>
  );
}

function QuestionBody({ decision, question, view }: { decision: Decision; question: Question; view: SheetView }) {
  const answers = view.answers ?? {};
  const value = answers[question.id];
  const picked = Array.isArray(value) ? value : typeof value === 'string' ? [value] : [];
  const own = typeof value === 'object' && !Array.isArray(value) ? value : undefined;
  const bot = bots[decision.by];
  return (
    <div className="flex flex-col gap-1.5">
      {question.suggest && (
        <p className="flex items-center gap-1.5 px-3 text-scope-body text-muted">
          <BotFace avatar={bot.avatar} name={bot.display_name} size={16} />
          建议：{question.suggest}
        </p>
      )}
      {question.type === 'text' ? (
        <div className="mx-3 flex items-center gap-2 rounded-xl border border-edge bg-field py-1.5 pl-3.5 pr-1.5 text-scope-lead">
          <span className="flex-1">{picked.length ? <span className="text-foreground">{picked.join('')}</span> : <span className="text-muted">{question.placeholder}</span>}</span>
          <span className="grid size-8 place-items-center rounded-lg text-muted">
            <Mic className="size-4" />
          </span>
        </div>
      ) : question.type === 'approve' ? (
        <dl className="flex flex-col gap-2.5 px-3 pt-1">
          {question.change && (
            <div className="mb-2 flex flex-col gap-2.5 border-b border-border pb-4">
              <span className="flex min-w-0 items-center gap-2 text-scope-body text-muted">
                <KeyRound className="size-3.5 shrink-0" />
                <span className="truncate font-mono text-foreground">{question.change.what}</span>
                <span className="shrink-0">· {question.change.where}</span>
              </span>
              <span className="flex items-center gap-3 text-scope-lead">
                <span className="rounded-lg bg-field px-3 py-1.5 text-muted">{question.change.from}</span>
                <ArrowRight className="size-4 text-muted" />
                <span className="inline-flex items-center gap-1.5 rounded-lg border border-edge bg-surface px-3 py-1.5 font-semibold text-foreground shadow-elevation-0">
                  <Fingerprint className="size-4" />
                  {question.change.to}
                </span>
              </span>
            </div>
          )}
          {question.options?.map((option) => (
            <div key={option.id} className="flex gap-3">
              <dt className="w-10 shrink-0 text-scope-lead font-semibold text-foreground">{option.label}</dt>
              <dd className="flex gap-1.5 text-scope-row leading-relaxed text-muted">
                <CornerDownRight className="mt-1 size-3 shrink-0" />
                {option.then}
              </dd>
            </div>
          ))}
        </dl>
      ) : (
        <div className="flex flex-col gap-0.5">
          {question.options?.map((option) => (
            <OptionRow
              key={option.id}
              option={option}
              many={question.type === 'many'}
              on={picked.includes(option.id)}
              rewrite={view.rewrite?.[question.id]}
              rewritable={question.rewritable}
            />
          ))}
          <OwnWords speaking={view.speaking === question.id} value={own} />
        </div>
      )}
    </div>
  );
}

function QuestionHead({ question, done, current, answer, fold }: { question: Question; done: boolean; current: boolean; answer?: string; fold?: 'open' | 'closed' }) {
  return (
    <div className="flex items-start gap-2.5 px-3">
      <TypeGlyph type={question.type} done={done} current={current} className="mt-1" />
      <div className="flex min-w-0 flex-1 flex-col">
        <h3 className={clsx('text-scope-heading font-semibold leading-relaxed', fold === 'closed' && done ? 'text-muted' : 'text-foreground')}>{question.title}</h3>
        {fold === 'closed' && done && <span className="text-scope-lead font-medium leading-snug text-foreground">{answer}</span>}
      </div>
      {fold && <ChevronDown className={clsx('mt-1 size-4 shrink-0 text-muted', fold === 'open' && 'rotate-180')} />}
    </div>
  );
}

function SubmitBar({ decision, view, className, start = false }: { decision: Decision; view: SheetView; className?: string; start?: boolean }) {
  const answers = view.answers ?? {};
  const done = doneCount(decision, answers);
  const total = decision.questions.length;
  const left = missing(decision, answers);
  const approve = decision.questions.find((q) => q.type === 'approve');
  return (
    <footer className={clsx('flex items-center gap-3 border-t border-border bg-popover', className)}>
      {!approve && <Signature types={decision.questions.map((q) => q.type)} done={done} current={done < total ? done : undefined} />}
      {left > 0 && !start && !approve && <span className="text-scope-body text-muted">还差 {left} 题</span>}
      {approve ? (
        <span className="ml-auto flex items-center gap-2">
          <Button type="button" variant="secondary" size="sm" disabled={view.passkey === 'pending'}>
            {approve.options?.[1]?.label}
          </Button>
          <Button type="button" variant="brand" size="sm" disabled={view.passkey === 'pending'} className="min-w-36">
            <Fingerprint className="size-4" />
            {view.passkey === 'pending' ? '等你的 Passkey…' : '用 Passkey 批准'}
          </Button>
        </span>
      ) : start ? (
        <Button type="button" variant="brand" size="sm" className="ml-auto min-w-24">
          开始回答
        </Button>
      ) : (
        <Button type="button" variant="brand" size="sm" disabled={left > 0} className="ml-auto min-w-24">
          提交
        </Button>
      )}
    </footer>
  );
}

// ---- full: desktop ------------------------------------------------------------------------------------

/** The full card on a desktop: the background and the follow-up on the left, the form on the right, one
 *  question open at a time (an answered one folds to its answer, the next opens). */
export function DecisionSheet({ decision, view = {}, shots, moreShots, presets }: { decision: Decision; view?: SheetView; shots?: Shot[]; moreShots?: number; presets: string[] }) {
  const answers = view.answers ?? {};
  const done = doneCount(decision, answers);
  return (
    <section className="relative flex max-h-full w-full flex-col overflow-hidden rounded-3xl border border-edge bg-popover shadow-elevation-3">
      <header className="flex items-start gap-6 border-b border-border px-8 pb-5 pt-6">
        <div className="flex min-w-0 flex-1 flex-col gap-2">
          <Who decision={decision} />
          <h1 className="text-2xl font-bold tracking-tight text-foreground">{decision.title}</h1>
        </div>
        <div className="flex shrink-0 items-center gap-5 pt-0.5">
          <Hold urgency={decision.urgency}>{decision.holds}</Hold>
          <X className="size-4 text-muted" />
        </div>
      </header>
      <div className="grid min-h-0 flex-1 grid-cols-2">
        <div className="relative flex min-h-0 flex-col gap-5 overflow-hidden border-r border-border bg-background/60 px-8 py-6">
          <div className="relative flex flex-col gap-5">
            <Brief decision={decision} split />
            {decision.attachments && <Attachments items={decision.attachments} shots={shots} more={moreShots} large />}
          </div>
          <div className="relative mt-auto border-t border-border pt-5">
            <FollowUp decision={decision} ask={view.ask} presets={presets} />
          </div>
        </div>
        <div className="flex min-h-0 flex-col">
          <div className="flex min-h-0 flex-1 flex-col divide-y divide-border overflow-hidden px-5">
            {decision.questions.map((question, index) => {
              const isDone = answered(question, answers);
              const open = view.open === question.id;
              return (
                <section key={question.id} className={clsx('flex flex-col gap-2 py-4', open && 'pb-5')}>
                  <QuestionHead
                    question={question}
                    done={isDone}
                    current={index === done}
                    answer={answerText(question, answers, Boolean(view.rewrite?.[question.id]))}
                    fold={open ? 'open' : 'closed'}
                  />
                  {open && <QuestionBody decision={decision} question={question} view={view} />}
                </section>
              );
            })}
          </div>
          <SubmitBar decision={decision} view={view} className="px-8 py-4" />
        </div>
      </div>
    </section>
  );
}

// ---- full: phone --------------------------------------------------------------------------------------

/** The full card on a phone: a sheet in one column that opens one part at a time. The background first;
 *  each question folds to its answer once answered, and the next one opens. */
export function DecisionSheetPhone({ decision, view = {}, shots, moreShots, presets }: { decision: Decision; view?: SheetView; shots?: Shot[]; moreShots?: number; presets: string[] }) {
  const answers = view.answers ?? {};
  const done = doneCount(decision, answers);
  const briefOpen = view.open === 'brief';
  return (
    <section className="flex h-full flex-col overflow-hidden rounded-t-3xl border border-b-0 border-edge bg-popover shadow-elevation-3-up">
      <span className="mx-auto mt-2.5 h-1.5 w-10 shrink-0 rounded-full bg-border-strong" aria-hidden />
      <header className="flex flex-col gap-2 px-5 pb-4 pt-3">
        <div className="flex items-center justify-between gap-3">
          <Who decision={decision} size={20} />
          <X className="size-4 shrink-0 text-muted" />
        </div>
        <h1 className="text-xl font-bold leading-snug tracking-tight text-foreground">{decision.title}</h1>
        <Hold urgency={decision.urgency}>{decision.holds}</Hold>
      </header>
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto border-t border-border">
        {briefOpen ? (
          <div className="flex flex-col gap-4 px-5 py-4">
            <Brief decision={decision} />
            {decision.attachments && <Attachments items={decision.attachments} shots={shots} more={moreShots} />}
            <FollowUp decision={decision} ask={view.ask} presets={presets} />
          </div>
        ) : (
          <div className="flex items-center gap-2.5 px-5 py-3">
            <span className="text-scope-heading font-semibold text-foreground">背景</span>
            <span className="min-w-0 flex-1 truncate text-scope-body text-muted">
              {[decision.attachments?.length ? `${decision.attachments.length} 个附件` : '', view.ask ? '你问过 1 句' : ''].filter(Boolean).join(' · ')}
            </span>
            <ChevronDown className="size-4 shrink-0 text-muted" />
          </div>
        )}
        <div className="flex flex-col divide-y divide-border border-t border-border">
          {decision.questions.map((question, index) => {
            const isDone = answered(question, answers);
            const open = view.open === question.id;
            return (
              <section key={question.id} className={clsx('flex flex-col gap-2 px-2 py-3', open && 'pb-4')}>
                <QuestionHead
                  question={question}
                  done={isDone}
                  current={index === done}
                  answer={answerText(question, answers, Boolean(view.rewrite?.[question.id]))}
                  fold={open ? 'open' : 'closed'}
                />
                {open && <QuestionBody decision={decision} question={question} view={view} />}
              </section>
            );
          })}
        </div>
      </div>
      <SubmitBar decision={decision} view={view} className="px-5 pb-7 pt-3.5" start={briefOpen && done === 0 && !decision.questions.some((q) => q.type === 'approve')} />
    </section>
  );
}

// ---- compact ------------------------------------------------------------------------------------------

/** One decision in a list. A single small question is answered right here; anything larger opens the sheet.
 *  `settled` draws it after the answer: one line of what was decided. `stacked` keeps the two-line layout a
 *  phone uses, for a narrow place on a desktop (a side panel). */
export function DecisionRow({ decision, settled, grouped = false, stacked = false }: { decision: Decision; settled?: { text: string; at: string }; grouped?: boolean; stacked?: boolean }) {
  const wide = (classes: string) => (stacked ? '' : classes);
  const types = decision.questions.map((q) => q.type);
  const only = decision.questions.length === 1 ? decision.questions[0] : null;
  const quick = only && only.type === 'one' && (only.options?.length ?? 0) <= 2 && only.options!.every((o) => o.label.length <= 6) ? only.options! : null;
  if (settled) {
    return (
      <div className={clsx('flex items-center gap-3 px-4 py-3', wide('md:px-5'))}>
        <span className="flex w-11 shrink-0 justify-start">
          <span className="grid size-4 place-items-center rounded-full bg-mint text-primary-foreground">
            <Check className="size-2.5" strokeWidth={3.5} />
          </span>
        </span>
        <div className={clsx('flex min-w-0 flex-1 flex-col gap-0.5', wide('md:flex-row md:items-baseline md:gap-3'))}>
          <span className="shrink-0 text-scope-row text-muted">{decision.title}</span>
          <span className={clsx('min-w-0 text-scope-lead font-medium text-foreground', wide('md:truncate'))}>已定：{settled.text}</span>
        </div>
        <span className="shrink-0 text-scope-meta text-muted">{settled.at}</span>
      </div>
    );
  }
  return (
    <div className={clsx('relative flex flex-col gap-2 px-4 py-3', wide('md:flex-row md:items-center md:gap-4 md:px-5'))}>
      <div className={clsx('relative flex min-w-0 flex-1 items-start gap-3', wide('md:items-center'))}>
        <span className={clsx('flex w-11 shrink-0 justify-start pt-1', wide('md:pt-0'))}>
          <Signature types={types} small />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className={clsx('text-scope-lead font-semibold leading-snug text-foreground', wide('md:truncate'))}>{decision.title}</span>
          {decision.chain && !grouped && (
            <span className="flex items-center gap-1 text-scope-meta text-muted">
              {decision.chain.map((name, index) => (
                <span key={name} className="flex items-center gap-1">
                  {index > 0 && <ChevronRight className="size-3" />}
                  {name}
                </span>
              ))}
              提的
            </span>
          )}
        </div>
      </div>
      <div className={clsx('relative flex items-center gap-3 pl-14', wide('md:pl-0'))}>
        <Hold urgency={decision.urgency} className={clsx('min-w-0 flex-1', wide('md:w-64 md:flex-none'))}>
          {decision.holds}
        </Hold>
        <span className={clsx('flex shrink-0 items-center justify-end gap-1.5', wide('md:w-44'))}>
          {quick
            ? quick.map((option) => (
                <Button key={option.id} type="button" size="sm" variant="secondary">
                  {option.label}
                </Button>
              ))
            : null}
          <ChevronRight className="size-4 text-muted" />
        </span>
      </div>
    </div>
  );
}
