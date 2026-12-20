// What a Bot writes itself on the page of one matter, around the live pieces (the list of what waits on the
// reader, the board): who wrote it and how long ago, the matter's name, where it stands in one sentence, and
// the dates ahead. The dates use the board's marks, so the page reads as the board does: grey is behind us,
// mint is being worked towards, a ring is still ahead. Props only.
import clsx from 'clsx';

import { BotFace } from '@/components/workbench/bots/BotFace';

import { bots } from './cases';
import { type Lang, t } from './copy';
import { PhaseMark } from './marks';
import type { Matter, Step } from './matter';

/** The dates of a matter, in order. A hairline runs from each to the next. */
export function Steps({ steps, lang = 'zh', className }: { steps: Step[]; lang?: Lang; className?: string }) {
  return (
    <ol className={clsx('flex', className)}>
      {steps.map((step, index) => (
        <li key={step.label} className={clsx('flex min-w-0 flex-col gap-1.5', index < steps.length - 1 && 'flex-1')}>
          <span className="flex h-2 items-center gap-2 pr-2">
            <PhaseMark phase={step.state} lang={lang} label={step.label} />
            {index < steps.length - 1 && <span aria-hidden className="h-px flex-1 bg-border-strong" />}
          </span>
          <span className="flex flex-col pr-3">
            <span className={clsx('truncate text-scope-row font-semibold', step.state === 'done' ? 'text-muted' : 'text-foreground')}>{step.label}</span>
            <span className="truncate text-scope-meta text-muted">{step.when}</span>
          </span>
        </li>
      ))}
    </ol>
  );
}

/** The head of a matter's page. `name` is the Bot's name as the reader's language has it. On a desktop it
 *  sits on the board's four columns: the words in the first two, the dates from where the third starts. */
export function MatterHead({ matter, name, lang = 'zh', phone = false, className }: { matter: Matter; name: string; lang?: Lang; phone?: boolean; className?: string }) {
  const bot = bots[matter.by];
  return (
    <header className={clsx(phone ? 'flex flex-col gap-4' : 'grid grid-cols-4 items-end gap-x-3.5', className)}>
      <div className={clsx('flex min-w-0 flex-col gap-2', !phone && 'col-span-2')}>
        <div className="flex items-center gap-2 text-scope-row text-muted">
          <BotFace avatar={bot.avatar} name={name} size={20} />
          <span className="font-semibold text-foreground">{name}</span>
          <span>· {t(lang, 'live.matter.wrote', { age: matter.wrote })}</span>
        </div>
        <h1 className={clsx('font-bold tracking-tight text-foreground', phone ? 'text-2xl' : 'text-3xl')}>{matter.title}</h1>
        <p className="text-pretty text-scope-lead leading-relaxed text-foreground">{matter.line}</p>
      </div>
      <Steps steps={matter.steps} lang={lang} className={clsx(!phone && 'col-span-2 pb-0.5')} />
    </header>
  );
}
