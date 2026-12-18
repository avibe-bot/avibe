// Hermetic fixture rendering the real shipped composer and locked voice surfaces
// so Playwright can assert GPU compositor-only animations and reduced-motion static
// frames directly against Chromium and WebKit (zero backend requests).
import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

import { ApiProvider } from '../../src/context/ApiContext';
import { BotsContext, type BotsState } from '../../src/context/BotsContext';
import { ToastProvider } from '../../src/context/ToastProvider';
import { UnsavedChangesContext } from '../../src/context/unsavedChangesContext';
import { MobileBotCenter } from '../../src/components/MobileChrome';
import { ComposerHoldActiveSurface } from '../../src/components/voice/ComposerHoldActiveSurface';
import type { HoldView } from '../../src/components/voice/MainBotVoice';
import { Composer } from '../../src/components/workbench/Composer';
import { BotHoldActiveLayer } from '../../src/components/workbench/bots/BotHoldActiveLayer';
import { BotHoldContext, type HeldBot } from '../../src/components/workbench/bots/BotHoldContext';
import { BotStrip } from '../../src/components/workbench/bots/BotStrip';
import type { Bot } from '../../src/lib/bots';
import '../../src/i18n';
import '../../src/index.css';

const noop = () => {};

const bots: Bot[] = [
  {
    handle: 'main',
    display_name: 'Vibey',
    avatar: { kind: 'mascot' },
    role: '',
    agent_name: 'main',
    session_id: 'ses_main',
    builtin: true,
    hide_details: true,
  },
  {
    handle: 'cso',
    display_name: 'Security lead',
    avatar: null,
    role: '',
    agent_name: 'cso',
    session_id: 'ses_cso',
    builtin: false,
    hide_details: true,
  },
];

const botsState: BotsState = {
  enabled: true,
  canManage: true,
  bots,
  loaded: true,
  listed: true,
  mainBot: bots[0],
  limit: { count: 1, max: 5 },
  atLimit: false,
  statusBySession: {},
  botForSession: (sessionId) => bots.find((each) => each.session_id === sessionId),
  botForAgent: (name) => bots.find((each) => each.agent_name === name),
  botForHandle: (handle) => bots.find((each) => each.handle === handle),
  displayName: (each) => each.display_name || 'Vibey',
  afterWrite: async () => undefined,
  holdOrder: () => noop,
  setHideDetails: async () => true,
  openProfile: noop,
  profileRequest: null,
  closeProfile: noop,
};

const heldLocked: HeldBot = {
  handle: 'cso',
  phase: 'locked',
  progress: 1,
  ringDurationMs: null,
  pointer: 'mouse',
  over: 'home',
};

const lockedHoldView: HoldView = {
  phase: 'locked',
  over: 'home',
  interruptReason: null,
  text: 'Locked voice recording',
  stash: '',
  seconds: 10,
  outcome: null,
  canRetry: false,
  sendInterrupted: noop,
  sendLocked: noop,
  cancelLocked: noop,
  editLocked: noop,
  retry: noop,
  discard: noop,
  dismiss: noop,
  pointer: 'mouse',
};

export function GpuAnimationsFixture() {
  return (
    <div data-gpu-animations-fixture className="min-h-dvh space-y-8 bg-background p-6 text-foreground">
      <section data-gpu-case="composer-working" className="max-w-[540px]">
        <Composer sessionId="ses-working" onSend={noop} layout="stacked" busy />
      </section>

      <section data-gpu-case="composer-idle" className="max-w-[540px]">
        <Composer sessionId="ses-idle" onSend={noop} layout="stacked" busy={false} />
      </section>

      <section data-gpu-case="voice-box-locked" className="relative h-14 w-[360px]">
        <ComposerHoldActiveSurface phase="locked" seconds={10} level={null} onSendLocked={noop} />
      </section>

      <section data-gpu-case="mobile-bot-locked" className="flex h-24 w-32 items-end pt-8">
        <MobileBotCenter
          avatar={{ kind: 'mascot' }}
          name="Vibey"
          label="Open Vibey"
          unread={0}
          running={false}
          onClick={noop}
          phase="locked"
        />
      </section>

      <section data-gpu-case="bot-strip-locked" className="w-[240px]">
        <BotsContext.Provider value={botsState}>
          <BotHoldContext.Provider value={{ held: heldLocked }}>
            <BotStrip unreadBySession={{}} />
          </BotHoldContext.Provider>
        </BotsContext.Provider>
      </section>

      <section data-gpu-case="bot-hold-active-layer">
        <BotHoldActiveLayer
          hold={lockedHoldView}
          bot={{ name: 'PM', avatar: null }}
          handle="pm"
          pointer="mouse"
        />
      </section>
    </div>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ToastProvider>
      <ApiProvider>
        <UnsavedChangesContext.Provider value={{ setRegistration: noop, authorizeRouteAction: () => null }}>
          <MemoryRouter>
            <GpuAnimationsFixture />
          </MemoryRouter>
        </UnsavedChangesContext.Provider>
      </ApiProvider>
    </ToastProvider>
  </StrictMode>,
);
