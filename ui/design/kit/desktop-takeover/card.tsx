// The shell's own card while a take-over runs, and after one that was left unfinished
// (ui/design: desktop/takeover/running-*, rolling-back, recovering, unrecovered). It is the shipped
// start-up card (`bootstrapDom.ts`, `bootstrap.css`) with these lines: the Workbench cannot draw them,
// because its server is the thing being stopped.
import { useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import logoImg from '@/assets/logo.png';
import '@/desktop/bootstrap.css';
import { applyBootstrapCardView, mountBootstrapCard, type BootstrapCardElements } from '@/desktop/bootstrapDom';
import type { BootstrapCardView, BootstrapCatalog, BootstrapMessagePart } from '@/desktop/bootstrapView';
import enJson from '@/i18n/en.json';
import zhJson from '@/i18n/zh.json';

import { takeoverCopy, type TakeoverCopy } from './copy';

export type TakeoverCardState = 'stopping' | 'starting' | 'updatingCli' | 'rollingBack' | 'recovering' | 'unrecovered';

const text = (value: string): BootstrapMessagePart[] => [{ kind: 'text', text: value }];

function viewOf(state: TakeoverCardState, copy: TakeoverCopy): BootstrapCardView {
  const running = (message: string, hint: string): BootstrapCardView => ({
    phase: 'starting',
    message,
    messageParts: text(message),
    hint,
    hintParts: text(hint),
    showHint: true,
    showTrack: true,
    origin: null,
    showRetry: false,
    showHelp: false,
    showActions: false,
    documentTitle: 'Avibe',
  });
  // No duration: the usual case is seconds and the worst is minutes, so neither can be promised.
  if (state === 'recovering') return running(copy.offered.recovering, copy.offered.keepOpen);
  if (state === 'unrecovered') {
    const [before, command, after] = copy.offered.unrecoveredDo;
    return {
      phase: 'failed',
      message: `${before}${command}${after}`,
      messageParts: [{ kind: 'text', text: before }, { kind: 'command', text: command }, { kind: 'text', text: after }],
      hint: copy.offered.unrecoveredWhy.join(''),
      // Each sentence keeps to its own row, as the shipped card keeps a command whole.
      hintParts: copy.offered.unrecoveredWhy.length > 1 ? copy.offered.unrecoveredWhy.map((sentence) => ({ kind: 'nowrap', text: sentence })) : text(copy.offered.unrecoveredWhy[0]),
      showHint: true,
      showTrack: false,
      origin: null,
      showRetry: true,
      showHelp: false,
      showActions: true,
      documentTitle: 'Avibe',
    };
  }
  return running(copy.progress[state], copy.offered.keepOpen);
}

export function TakeoverCard({ state }: { state: TakeoverCardState }) {
  const { i18n } = useTranslation();
  const english = i18n.language.toLowerCase().startsWith('en');
  const hostRef = useRef<HTMLDivElement | null>(null);
  const cardRef = useRef<BootstrapCardElements | null>(null);

  useLayoutEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    cardRef.current = mountBootstrapCard(host, logoImg);
    return () => {
      cardRef.current = null;
      host.replaceChildren();
    };
  }, []);

  useLayoutEffect(() => {
    const card = cardRef.current;
    if (!card) return;
    const catalog = (english ? enJson : zhJson).desktopBootstrap as BootstrapCatalog;
    applyBootstrapCardView(card, viewOf(state, takeoverCopy(i18n.language)), catalog);
  }, [english, i18n.language, state]);

  return <div ref={hostRef} className="size-full" />;
}
