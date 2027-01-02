// Proposed: two native iOS sheets the web cannot render, drawn as stand-ins in the form of the shipped
// `HealthConsentView` (ios/Avibe/HealthConsentView.swift): a sheet with its title in the bar, a grouped
// form, and the buttons in the bar below. One asks before what he sends goes to AI services; the other
// is the Apple Health sheet as shipped, and as a member of an Avibe meets it. Static: no handlers, no
// effects, tokens from ui/src/index.css only.
import type { ReactNode } from 'react';
import { Heart, Info, Mic } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { VendorGlyph } from '@/components/settings/models/vendorGlyph';
import { cn } from '@/lib/utils';
import { useDraft } from './draft';
import { DimmedUnderlying } from './ios-schedule-confirmation';

/** The page the sheet covers, pushed back and dimmed as iOS presents a sheet, and the sheet over it. */
function FormSheet({
  underneath,
  title,
  details = false,
  done,
  fit = false,
  bar,
  children,
}: {
  underneath: ReactNode;
  title: string;
  /** The button at the bar's end that opens the sheet's details. */
  details?: boolean;
  /** The word at the bar's end that closes the sheet (the details sheet has no buttons below). */
  done?: string;
  /** As tall as what it says (a sheet of little content), the page behind it in view; else the full sheet. */
  fit?: boolean;
  bar?: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className="relative h-full">
      <DimmedUnderlying scaled={!fit}>{underneath}</DimmedUnderlying>
      <section
        aria-modal="true"
        data-form-sheet={fit ? 'fit' : 'full'}
        className={cn(
          'absolute inset-x-0 bottom-0 z-20 flex flex-col overflow-hidden rounded-t-3xl bg-background text-foreground shadow-elevation-3-up',
          !fit && 'top-[calc(env(safe-area-inset-top)+0.75rem)]',
        )}
      >
        <header className="relative flex h-14 shrink-0 items-center justify-center px-12">
          <h1 className="truncate text-[17px] font-semibold leading-6">{title}</h1>
          {details && <Info aria-hidden className="absolute right-4 size-[22px] text-primary-ink" />}
          {done && <span className="absolute right-4 text-[17px] font-semibold leading-6 text-primary-ink">{done}</span>}
        </header>
        <div className={cn('px-4 pb-4', !fit && 'min-h-0 flex-1 overflow-y-auto')}>{children}</div>
        {bar ? (
          <footer className={cn('flex shrink-0 flex-col gap-2 bg-background px-5 pt-3 pb-[calc(env(safe-area-inset-bottom)+0.25rem)]', !fit && 'border-t border-edge')}>{bar}</footer>
        ) : <div className="h-[calc(env(safe-area-inset-bottom)+0.5rem)] shrink-0" />}
      </section>
    </div>
  );
}

const group = 'divide-y divide-border overflow-hidden rounded-xl bg-surface';
const row = 'flex min-h-11 items-center gap-3 px-4 py-2.5 text-[17px] leading-[22px]';
const yes = 'flex min-h-12 items-center justify-center rounded-xl bg-primary text-[17px] font-semibold text-primary-foreground';
const later = 'flex min-h-11 items-center justify-center text-[17px] text-muted';

export type AiService = { name: string; vendor?: string };

/** What an Avibe names when it cannot say which services it uses. */
export const ANY_SERVICE: AiService[] = [
  { name: 'Anthropic', vendor: 'anthropic' },
  { name: 'OpenAI', vendor: 'openai' },
  { name: 'Google', vendor: 'gemini' },
];

/** The one question before an Avibe is opened. One sentence with the Avibe as its subject, then the
 *  services as a plain list that says who does what: each name with its mark where the product has one,
 *  and a small word at the row's end. `others` ends the list of an Avibe that cannot say which. Without
 *  `speech` (an Avibe where speech is not offered) the sentence and the list leave it out. */
export function AiServicesQuestion({
  instance,
  services,
  others = false,
  speech = true,
  underneath,
}: {
  instance: string;
  services: AiService[];
  others?: boolean;
  speech?: boolean;
  underneath: ReactNode;
}) {
  const t = useDraft();
  const { language } = useTranslation().i18n;
  // Chinese: each phrase stays whole when the sentence breaks.
  const phrases = speech
    ? [`「${instance}」`, '用下面这几家来', '回答你、', '听写你的语音，', '你在这里发的', '消息、图片、文件和语音', '会发给它们。']
    : [`「${instance}」`, '用下面这几家来', '回答你，', '你在这里发的', '消息、图片和文件', '会发给它们。'];
  const sentence = speech
    ? `${instance} uses the services below to answer you and to turn your speech into text. Messages, photos, files, and voice you send here go to them.`
    : `${instance} uses the services below to answer you. Messages, photos, and files you send here go to them.`;
  const what = 'max-w-[9.5rem] shrink-0 text-right text-[15px] leading-5 text-muted';
  return (
    <FormSheet
      underneath={underneath}
      title={t('开始之前', 'Before you start')}
      fit
      bar={(
        <>
          <span className={yes}>{t('同意并继续', 'Agree and Continue')}</span>
          <span className={later}>{t('暂不', 'Not Now')}</span>
        </>
      )}
    >
      <p data-ai-text="" className="px-4 pt-1 text-[17px] leading-[24px]">
        {language.startsWith('en') ? sentence : phrases.map((phrase) => <span key={phrase} className="inline-block">{phrase}</span>)}
      </p>
      <ul data-ai-services="" className={cn(group, 'mt-3')}>
        {services.map((service) => (
          <li key={service.name} className={row}>
            {/* The product's own mark, a third larger than the model list draws it. */}
            <span className="grid w-6 shrink-0 scale-[1.3] place-items-center">
              {service.vendor && <VendorGlyph vendor={service.vendor} />}
            </span>
            <span className="min-w-0 flex-1">{service.name}</span>
            <span className={what}>{t('回答你', 'answers you')}</span>
          </li>
        ))}
        {others && (
          <li className={row}>
            <span className="w-6 shrink-0" />
            {t('或这台 Avibe 上接好的其他服务', 'or another service set up on this Avibe')}
          </li>
        )}
        {speech && (
          <li data-ai-speech="" className={row}>
            {/* The product has no mark of this service: its own microphone stands for what the row does. */}
            <span className="grid w-6 shrink-0 place-items-center">
              <Mic aria-hidden className="size-[18px]" />
            </span>
            <span className="min-w-0 flex-1">{t('阿里云百炼', 'Alibaba Cloud Model Studio')}</span>
            {/* The two uses stay whole each when the word takes two lines. */}
            <span className={what}>
              <span className="inline-block whitespace-pre">{t('听写、', 'speech to text, ')}</span>
              <span className="inline-block">{t('念出来', 'read aloud')}</span>
            </span>
          </li>
        )}
      </ul>
      <p className="px-4 pt-4 text-[13px] leading-[18px] text-primary-ink">{t('隐私政策', 'Privacy Policy')}</p>
    </FormSheet>
  );
}

/** The Apple Health sheet (`HealthConsentView`), with the App's own words. `member`: somebody who uses
 *  an Avibe that is not his cannot connect, so his sheet says where the data would go, which kinds, and
 *  that one sentence; nothing of what connecting does. `full` keeps that sheet at the full height. */
export function AppleHealthSheet({
  instance,
  origin,
  member = false,
  full = false,
  told,
  replaces,
  connected,
  underneath,
}: {
  instance: string;
  origin: string;
  member?: boolean;
  full?: boolean;
  /** The one sentence on who can read the data; with it the sheet is the short one. */
  told?: ReactNode;
  /** The Avibe this iPhone syncs to now, which connecting replaces: one more row of the short sheet. */
  replaces?: string;
  /** He is connected: when it last came, and the two ways to end it in the buttons' place. */
  connected?: { last: string };
  underneath: ReactNode;
}) {
  const t = useDraft();
  const target = (
    <div className={cn(row, 'justify-between')}>
      <span>{t('同步到', 'Sync to')}</span>
      <span className="min-w-0 truncate text-muted">{instance}</span>
    </div>
  );
  const kinds = (
    <div className={row}>
      <Heart aria-hidden className="size-5 shrink-0 text-primary-ink" />
      {t('步数、活动、锻炼、睡眠和心率', 'Steps, activity, workouts, sleep, and heart rate')}
    </div>
  );
  if (connected) {
    return (
      <FormSheet
        underneath={underneath}
        title={t('Apple 健康', 'Apple Health')}
        details
        fit
        bar={(
          <>
            <span data-health-stop="" className="flex min-h-12 items-center justify-center rounded-xl border border-edge bg-surface text-[17px] font-semibold">
              {t('停止同步', 'Stop Syncing')}
            </span>
            {/* The one that cannot be undone: the App's red, as text. */}
            <span data-health-clear="" className="flex min-h-11 items-center justify-center text-[17px] text-destructive-ink">{t('停止并清空', 'Stop and Clear')}</span>
          </>
        )}
      >
        <div className={cn(group, 'mt-2')}>
          {target}
          <div className={cn(row, 'justify-between')}>
            <span>{t('上次同步', 'Last synced')}</span>
            <span className="min-w-0 truncate text-muted">{connected.last}</span>
          </div>
          {kinds}
        </div>
      </FormSheet>
    );
  }
  if (told) {
    // Everybody his own: whoever may connect reads one sentence on who can read it; the rest is behind
    // the details button. As tall as what it says.
    return (
      <FormSheet
        underneath={underneath}
        title={t('连接 Apple 健康', 'Connect Apple Health')}
        details
        fit
        bar={(
          <>
            <span className={yes}>{t('允许并继续', 'Allow and Continue')}</span>
            <span className={later}>{t('暂不连接', 'Not Now')}</span>
          </>
        )}
      >
        <div className={cn(group, 'mt-2')}>
          {target}
          {replaces && (
            <div data-health-replaces="" className={cn(row, 'justify-between')}>
              <span>{t('替换', 'Replaces')}</span>
              <span className="min-w-0 truncate text-muted">{replaces}</span>
            </div>
          )}
          {kinds}
        </div>
        <p data-health-told="" className="px-4 pt-4 text-[17px] leading-[24px]">{told}</p>
      </FormSheet>
    );
  }
  if (member) {
    return (
      <FormSheet
        underneath={underneath}
        title={t('连接 Apple 健康', 'Connect Apple Health')}
        fit={!full}
        bar={<span className="flex min-h-11 items-center justify-center text-[17px] text-primary-ink">{t('好', 'OK')}</span>}
      >
        <div className={cn(full && 'flex h-full flex-col')}>
          <div className={cn(group, 'mt-2')}>
            {target}
            {kinds}
          </div>
          <p data-health-member="" className={cn('flex items-center justify-center px-4 text-center text-[17px] leading-[22px]', full ? 'flex-1' : 'pt-7 pb-3')}>
            {t('只有这台 Avibe 的主人能连接。', 'Only the owner of this Avibe can connect.')}
          </p>
        </div>
      </FormSheet>
    );
  }
  return (
    <FormSheet
      underneath={underneath}
      title={t('连接 Apple 健康', 'Connect Apple Health')}
      details
      bar={(
        <>
          <span className={yes}>{t('允许并继续', 'Allow and Continue')}</span>
          <span className={later}>{t('暂不连接', 'Not Now')}</span>
        </>
      )}
    >
      <div className={cn(group, 'mt-2')}>
        {target}
        <div className={cn(row, 'text-[13px] leading-[18px] text-muted')}>{origin}</div>
        {kinds}
      </div>
      {[
        t(`将这些数据同步到 ${instance}。`, `Sync this data to ${instance}.`),
        t(
          '你实例上的 Agent 可以读取这些数据。如果你让其他人使用你的实例，他们也可能通过 Agent 读到。可随时断开并清空。',
          'The Agents on your instance can read this data. If you let other people use your instance, they may reach it through those Agents too. You can disconnect and clear it at any time.',
        ),
        t(
          '你的 Agent 可能把数据发给它使用的 AI 模型服务，数据也会留在用到它的会话里。',
          'Your Agents may send this data to the AI model services they use, and it stays in the conversations that used it.',
        ),
      ].map((sentence) => (
        <div key={sentence} className={cn(group, 'mt-5')}>
          <p className="px-4 py-2.5 text-[17px] leading-[22px]">{sentence}</p>
        </div>
      ))}
    </FormSheet>
  );
}

/** Behind the sheet's details button, for everybody: where it goes, and four short lines on one ground.
 *  `replaces` names the Avibe this iPhone syncs to now. */
export function AppleHealthDetails({
  instance,
  origin,
  replaces,
  underneath,
}: {
  instance: string;
  origin: string;
  replaces?: string;
  underneath: ReactNode;
}) {
  const t = useDraft();
  const en = useTranslation().i18n.language.startsWith('en');
  // Chinese: each half stays whole when a line breaks.
  const lines: [string[], string][] = [
    [['Avibe 只读取你允许的数据，', '不会写入 Apple 健康。'], 'Avibe reads only what you allow and never writes to Apple Health.'],
    [['数据存在这台 Avibe 上，', '也会留在用到它的会话里。'], 'The data is kept on this Avibe and stays in the conversations that used it.'],
    [['随时可以在「Apple 健康」里', '停止或清空。'], 'Stop or clear it under Apple Health at any time.'],
    replaces
      ? [['一台 iPhone 一次只同步到一台 Avibe，', `连接后会替换「${replaces}」。`], `An iPhone syncs to one Avibe at a time; connecting replaces ${replaces}.`]
      : [['一台 iPhone 一次只同步到一台 Avibe，', '连接后会替换原来的。'], 'An iPhone syncs to one Avibe at a time; connecting replaces the previous one.'],
  ];
  return (
    <FormSheet underneath={underneath} title={t('隐私与连接说明', 'Privacy and connection details')} done={t('好', 'OK')} fit>
      <div className={cn(group, 'mt-2')}>
        <div className={cn(row, 'justify-between')}>
          <span>{t('同步到', 'Sync to')}</span>
          <span className="min-w-0 truncate text-muted">{instance}</span>
        </div>
        <div className={cn(row, 'text-[13px] leading-[18px] text-muted')}>{origin}</div>
      </div>
      <ul data-health-details="" className={cn(group, 'mt-5')}>
        {lines.map(([zh, english]) => (
          <li key={english} className="px-4 py-2.5 text-[17px] leading-[22px]">
            {en ? english : zh.map((half) => <span key={half} className="inline-block">{half}</span>)}
          </li>
        ))}
      </ul>
    </FormSheet>
  );
}

/** The system's own question before an act that cannot be undone, as iOS brings it up from the lower edge,
 *  where the finger pressed: what it asks and one line, the answer in the App's red, and the way back apart
 *  from it. What the sheet says above stays in view. The system draws it; this stands in for it. */
export function SystemQuestion({ title, message, answer, cancel }: { title: string; message: string; answer: string; cancel: string }) {
  return (
    <div className="absolute inset-0 z-40 flex flex-col justify-end bg-foreground/25 px-2 pb-[calc(env(safe-area-inset-bottom)+0.25rem)]">
      <div role="alertdialog" data-system-question="" className="overflow-hidden rounded-2xl bg-surface text-center shadow-elevation-3">
        <div className="px-5 py-3.5 text-[13px] leading-[18px] text-muted">
          <p className="font-semibold">{title}</p>
          <p className="mt-0.5">{message}</p>
        </div>
        <div className="border-t border-border py-4 text-[20px] leading-[25px] text-destructive-ink">{answer}</div>
      </div>
      <div className="mt-2 rounded-2xl bg-surface py-4 text-center text-[20px] font-semibold leading-[25px] text-primary-ink shadow-elevation-3">{cancel}</div>
    </div>
  );
}
