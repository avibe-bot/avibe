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

import { INSTALL_COMMAND, takeoverCopy, type TakeoverCopy } from './copy';

/** Three ways a switch can end unrecovered, each with the one instruction that is true for it.
 *  unrecovered: the command-line launcher is still in place, so a terminal can start it.
 *  unrecoveredDesktop: Desktop's own Avibe or its vibe command is in place, so only reopening Desktop helps.
 *  unrecoveredReinstall: Desktop's vibe command is in place and the command-line Avibe cannot be started as
 *  it is (the pointer is gone, or the restore itself failed), so the installer has to run again; its line is
 *  on the card, in the card's own mono row, which the shell lets a person select. */
export type TakeoverCardState = 'stopping' | 'starting' | 'updatingCli' | 'rollingBack' | 'recovering' | 'unrecovered' | 'unrecoveredDesktop' | 'unrecoveredReinstall';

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
  if (state === 'unrecovered' || state === 'unrecoveredDesktop' || state === 'unrecoveredReinstall') {
    // The two forms that name a command keep it whole on its row, as the shipped card does.
    const typed = state === 'unrecovered' ? copy.offered.unrecoveredDo : state === 'unrecoveredReinstall' ? copy.offered.unrecoveredReinstallDo : null;
    const message = typed ? typed.join('') : copy.offered.unrecoveredDesktopDo;
    // Try again only where it can work: with Desktop's own Avibe serving, it cannot adopt anything.
    const retry = state !== 'unrecoveredDesktop';
    return {
      phase: 'failed',
      message,
      messageParts: typed ? [{ kind: 'text', text: typed[0] }, { kind: 'command', text: typed[1] }, { kind: 'text', text: typed[2] }] : text(message),
      hint: copy.offered.unrecoveredWhy.join(''),
      // Each sentence keeps to its own row, as the shipped card keeps a command whole.
      hintParts: copy.offered.unrecoveredWhy.length > 1 ? copy.offered.unrecoveredWhy.map((sentence) => ({ kind: 'nowrap', text: sentence })) : text(copy.offered.unrecoveredWhy[0]),
      showHint: true,
      showTrack: false,
      origin: state === 'unrecoveredReinstall' ? INSTALL_COMMAND : null,
      showRetry: retry,
      showHelp: false,
      showActions: retry,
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
