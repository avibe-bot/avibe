import { StrictMode, useEffect, useRef } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { MobileBotCenter } from '../../src/components/MobileChrome';
import { MainBotHoldOverlay, MainBotVoiceToast } from '../../src/components/voice/MainBotVoice';
import { VoiceArcOverlay } from '../../src/components/voice/VoiceArcOverlay';
import { fallbackVoiceArc, viewportArcRoot } from '../../src/components/voice/voiceArc';
import { VoiceCard } from '../../src/components/voice/VoiceCard';
import { useHoldToTalk } from '../../src/components/voice/useHoldToTalk';
import { BotHoldProvider } from '../../src/components/workbench/bots/BotHold';
import { BotStrip } from '../../src/components/workbench/bots/BotStrip';
import { Composer, type ComposerHandle } from '../../src/components/workbench/Composer';
import { ApiProvider } from '../../src/context/ApiContext';
import { BotsContext, type BotsState } from '../../src/context/BotsContext';
import { InstanceAuthorizationContext } from '../../src/context/InstanceAuthorizationContext';
import { ToastProvider } from '../../src/context/ToastProvider';
import { UnsavedChangesContext } from '../../src/context/unsavedChangesContext';
import type { Bot } from '../../src/lib/bots';
import { OWNER_INSTANCE_CAPABILITIES } from '../../src/lib/sessionInfo';
import { setVoiceVocabulary } from '../../src/lib/voiceVocabulary';
import i18n from '../../src/i18n';
import '../../src/index.css';
import { loadDeferredParts } from '../../src/components/deferredParts';

void i18n.changeLanguage('en');

declare global {
  interface Window {
    voiceCaptureEvents: Record<string, unknown>[];
    voiceShortcutTest: {
      sent: string[];
      /** Messages spoken by holding the composer, with what they were sent with. */
      spoken: { text: string; metadata: Record<string, unknown> }[];
      /** Times the main Bot's conversation was opened (a tap, or the sent toast's View). */
      opened: number;
      /** Messages a Bot's avatar sent, by its Session (`?surface=strip`). */
      posted: { session: string; text: string; metadata: Record<string, unknown> }[];
      /** The conversation each transcription request carried (the local relay's JSON). */
      transcribed: { reply?: string; user_previous?: string; vocabulary?: string[] }[];
      /** Conversations a hold read its context from, by Session. */
      contextReads: string[];
    };
  }
}

window.voiceShortcutTest = { sent: [], spoken: [], opened: 0, posted: [], transcribed: [], contextReads: [] };
window.voiceCaptureEvents = [];
// The Bots' shown names, as BotsProvider publishes them: every dictation is to hear them exactly.
setVoiceVocabulary(['Vibey', 'Product']);

/** Each fixture conversation's last two rows: the user's message, then the Agent's reply. */
const conversationTail = (session: string) => [
  { id: `${session}-ask`, author: 'user', type: 'user', text: `Question for ${session}`, content: {}, metadata: {} },
  { id: `${session}-reply`, author: 'agent', type: 'result', text: `Answer from ${session}`, content: {}, metadata: {} },
];

window.fetch = async (input, init) => {
  const url = new URL(
    typeof input === 'string' ? input : input instanceof URL ? input.href : input.url,
    location.origin,
  );
  if (url.pathname === '/api/asr/status') {
    return new Response(JSON.stringify({ available: true, max_file_bytes: 25_000_000 }), {
      headers: { 'Content-Type': 'application/json' },
    });
  }
  if (url.pathname === '/api/asr/telemetry') {
    window.voiceCaptureEvents.push(JSON.parse(String(init?.body ?? '{}')) as Record<string, unknown>);
    return new Response('{}', { headers: { 'Content-Type': 'application/json' } });
  }
  if (url.pathname === '/api/cloud/token') {
    return new Response(JSON.stringify({ error: 'fixture local ASR only' }), { status: 503 });
  }
  if (url.pathname === '/api/asr/transcribe') {
    const body = JSON.parse(String(init?.body ?? '{}')) as { reply?: string; user_previous?: string; vocabulary?: string[] };
    window.voiceShortcutTest.transcribed.push({ reply: body.reply, user_previous: body.user_previous, vocabulary: body.vocabulary });
    return new Response(JSON.stringify({ text: 'Send this transcript', cleanup: 'success' }), {
      headers: { 'Content-Type': 'application/json' },
    });
  }
  const posted = url.pathname.match(/^\/api\/sessions\/([^/]+)\/messages$/);
  if (posted && (init?.method ?? 'GET') === 'GET') {
    const session = decodeURIComponent(posted[1]);
    window.voiceShortcutTest.contextReads.push(session);
    return new Response(JSON.stringify({ messages: conversationTail(session), next_after_id: null }), {
      headers: { 'Content-Type': 'application/json' },
    });
  }
  if (posted && init?.method === 'POST') {
    const body = JSON.parse(String(init.body)) as { text: string; metadata: Record<string, unknown> };
    window.voiceShortcutTest.posted.push({ session: decodeURIComponent(posted[1]), text: body.text, metadata: body.metadata });
    return new Response(JSON.stringify({ id: `msg_${window.voiceShortcutTest.posted.length}`, session_id: posted[1], text: body.text }), {
      status: 201,
      headers: { 'Content-Type': 'application/json' },
    });
  }
  if (url.pathname === '/api/inbox') {
    return new Response(JSON.stringify({ sessions: [], next_cursor: null, unread_by_session: {}, unread_total: 0, unread_sessions: 0 }), {
      headers: { 'Content-Type': 'application/json' },
    });
  }
  if (url.pathname === '/api/csrf-token') {
    return new Response(JSON.stringify({ csrf_token: 'fixture' }), {
      headers: { 'Content-Type': 'application/json' },
    });
  }
  throw new Error(`Unexpected fixture request: ${init?.method ?? 'GET'} ${url.pathname}`);
};

export function VoiceShortcutHarness() {
  const composerRef = useRef<ComposerHandle>(null);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      composerRef.current?.handleVoiceShortcut(event, true);
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, []);
  // `?transcript=long`: under a conversation that scrolls, as Chat lays it out (ChatPage's
  // transcript: a flexible scroller above the composer, left scrolled to its newest row).
  const transcript = new URLSearchParams(location.search).get('transcript') === 'long';
  const scrollerRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const scroller = scrollerRef.current;
    if (scroller) scroller.scrollTop = scroller.scrollHeight;
  }, []);
  // At the foot of the page, as in Chat: the take's card and its toast open above it.
  return (
    <div className={transcript ? 'flex h-dvh flex-col p-3' : 'flex min-h-dvh flex-col justify-end p-3'}>
      {transcript && (
        <div ref={scrollerRef} data-transcript className="min-h-0 flex-1 overflow-y-auto">
          <div className="flex flex-col gap-3 py-5">
            {Array.from({ length: 40 }, (_, index) => (
              <p key={index} className="rounded-xl bg-surface-2 px-4 py-3 text-[13px]">{`Row ${index + 1}`}</p>
            ))}
          </div>
        </div>
      )}
      <Composer
        ref={composerRef}
        sessionId="voice-shortcut-session"
        onSend={(text, _attachments, _references, metadata) => {
          window.voiceShortcutTest.sent.push(text);
          if (metadata) window.voiceShortcutTest.spoken.push({ text, metadata });
          return true;
        }}
        voiceTarget={{ name: 'Fix the cache', title: 'To “Fix the cache”' }}
        readVoiceContext={() => ({ reply: 'The cache is fixed on prod-7.', userPrevious: 'Is the cache fixed?' })}
        onSearchAgents={async () => []}
        onSearchSessions={async () => []}
      />
    </div>
  );
}

/** The phone tab bar's main Bot (`?surface=center`): hold it to speak, as MainBotTabBar wires it. */
export function MainBotCenterHarness() {
  const bot = { name: 'Vibey', avatar: { kind: 'mascot' as const } };
  const open = () => {
    window.voiceShortcutTest.opened += 1;
  };
  const hold = useHoldToTalk({
    send: async (text, metadata) => {
      window.voiceShortcutTest.sent.push(text);
      window.voiceShortcutTest.spoken.push({ text, metadata });
      return true;
    },
    onTap: open,
    context: () => ({ reply: 'Answer from ses_main', userPrevious: 'Question for ses_main' }),
  });
  const phase = { idle: 'idle', pressing: 'pressed', starting: 'recording', listening: 'recording', recording: 'recording', armed: 'armed', locked: 'locked', settling: 'settling', editing: 'idle', interrupted: 'idle' } as const;
  return (
    <>
      <nav className="fixed inset-x-0 bottom-0 flex h-(--mobile-nav-height) justify-center border-t border-border bg-surface">
        <MobileBotCenter avatar={bot.avatar} name={bot.name} label="Open Vibey" unread={0} running={false} onClick={open} phase={phase[hold.phase]} hold={hold.bind} />
      </nav>
      <MainBotHoldOverlay hold={hold} bot={bot} />
      <MainBotVoiceToast hold={hold} bot={bot} onView={open} />
    </>
  );
}

const fixtureBot = (handle: string, name: string, emoji: string, hue: number): Bot => ({
  handle,
  display_name: name,
  avatar: handle === 'main' ? { kind: 'mascot' } : { kind: 'emoji', emoji, hue },
  role: '',
  agent_name: handle,
  session_id: `ses_${handle}`,
  builtin: handle === 'main',
  hide_details: true,
});
const STRIP_BOTS = [
  fixtureBot('main', 'Vibey', '', 0),
  fixtureBot('pm', 'Product', '🧭', 42),
  fixtureBot('cso', 'Security', '🛡️', 200),
  fixtureBot('research', 'Research', '🔭', 265),
  fixtureBot('writer', 'Writer', '✍️', 150),
  fixtureBot('legal', 'Legal', '⚖️', 12),
  fixtureBot('finance', 'Finance', '🧾', 90),
  fixtureBot('designer', 'Designer', '🎨', 330),
  fixtureBot('analyst', 'Analyst', '📊', 220),
];
const stripBots: BotsState = {
  enabled: true,
  canManage: true,
  bots: STRIP_BOTS,
  loaded: true,
  listed: true,
  mainBot: STRIP_BOTS[0],
  limit: { count: 8, max: 8 },
  atLimit: true,
  statusBySession: {},
  botForSession: (sessionId) => STRIP_BOTS.find((bot) => bot.session_id === sessionId),
  botForAgent: (name) => STRIP_BOTS.find((bot) => bot.agent_name === name),
  botForHandle: (handle) => STRIP_BOTS.find((bot) => bot.handle === handle),
  displayName: (bot) => bot.display_name,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => true,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

/** Where a tap or the sent toast's View took the reader. */
function Opened() {
  return <output data-opened={useLocation().pathname} className="sr-only" />;
}

/** The Bots strip (`?surface=strip`): hold any Bot's avatar to speak to it, as BotHoldProvider wires
 *  it over the shell. More Bots than fit, so the strip also scrolls. */
export function BotStripHarness() {
  return (
    <MemoryRouter>
      <InstanceAuthorizationContext.Provider value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}>
        <ApiProvider>
          <UnsavedChangesContext.Provider value={{ setRegistration: () => {}, authorizeRouteAction: () => ({ runNavigation: (navigation) => navigation() }) }}>
            <BotsContext.Provider value={stripBots}>
              <BotHoldProvider>
                <div className="w-[248px] p-4 pt-24">
                  <BotStrip unreadBySession={{ ses_cso: 2 }} />
                </div>
                <Routes>
                  <Route path="*" element={<Opened />} />
                </Routes>
              </BotHoldProvider>
            </BotsContext.Provider>
          </UnsavedChangesContext.Provider>
        </ApiProvider>
      </InstanceAuthorizationContext.Provider>
    </MemoryRouter>
  );
}

/** Isolated VoiceCard header layout harness (`?surface=card-header&lang=zh|en`) at 390 px width. */
function VoiceCardHeaderHarness() {
  const params = new URLSearchParams(location.search);
  const lang = params.get('lang') === 'zh' ? 'zh' : 'en';
  const title60 = 'Issue #4696: config.json schema migration and fallback tests';
  const title = lang === 'zh' ? `发到「${title60}」` : `To “${title60}”`;
  return (
    <div className="flex w-[390px] flex-col gap-4 bg-background p-5">
      <div data-card-case="session-locked">
        <VoiceCard to={{ name: title60, title }} phase="locked" text="测试语音输入" seconds={6} />
      </div>
      <div data-card-case="session-near-cap">
        <VoiceCard to={{ name: title60, title }} phase="locked" text="测试语音输入" seconds={280} />
      </div>
      <div data-card-case="session-holding">
        <VoiceCard to={{ name: title60, title }} phase="recording" text="测试语音输入" seconds={6} />
      </div>
      <div data-card-case="avatar-locked">
        <VoiceCard to={{ name: title60, avatar: { kind: 'mascot' }, title }} phase="locked" text="测试语音输入" seconds={6} />
      </div>
      <div data-card-case="session-interrupted">
        <VoiceCard to={{ name: title60, title }} phase="interrupted" text="测试语音输入" seconds={6} reason="dropped" />
      </div>
    </div>
  );
}

/** Isolated hold-to-talk frosted glass harness (`?surface=glass&theme=light|dark&phase=recording|target|locked|armed`)
 *  rendered over dense high-contrast conversation text at 390×844 so both Chromium and WebKit
 *  can assert Backdrop-Root freedom and halo rim overlap, and Chromium can verify live blur pixels. */
function VoiceGlassHarness() {
  const params = new URLSearchParams(location.search);
  const theme = params.get('theme') === 'light' ? 'light' : 'dark';
  const rawPhase = params.get('phase');
  const phase = rawPhase === 'locked' || rawPhase === 'armed' ? rawPhase : 'recording';
  const over = rawPhase === 'target' ? 'lock' : phase === 'armed' ? 'cancel' : 'home';
  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
  }, [theme]);
  const geo = fallbackVoiceArc('composer', viewportArcRoot());
  return (
    <div data-theme={theme} className="min-h-dvh w-[390px] bg-background p-4 text-[15px] leading-relaxed text-foreground">
      <div className="space-y-3 pt-44">
        {Array.from({ length: 12 }, (_, idx) => (
          <div key={idx} className="rounded-2xl border border-mint/25 bg-mint-soft/40 p-3 font-semibold text-foreground">
            明白，已把 avault 签名与密钥边界相关的提交单独分组，并在每一条后面附上本地回归记录与影响范围说明，方便你直接对照检查。
          </div>
        ))}
      </div>
      <VoiceArcOverlay
        geo={geo}
        phase={phase}
        over={over}
        pointer="touch"
        seconds={8}
        heard
        card={<VoiceCard to={{ name: '首席安全官' }} phase={phase} text="令牌刷新那条先修吧" seconds={8} />}
        dialogLabel="Voice glass check"
      />
    </div>
  );
}

const params = new URLSearchParams(location.search);
const surface = params.get('surface');
if (params.get('lang') === 'zh') await i18n.changeLanguage('zh');
// The app loads these with the chat page and the first-screen prefetch.
await loadDeferredParts();
createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ToastProvider>
      {surface === 'glass'
        ? <VoiceGlassHarness />
        : surface === 'card-header'
          ? <VoiceCardHeaderHarness />
          : surface === 'center'
            ? <MainBotCenterHarness />
            : surface === 'strip'
              ? <BotStripHarness />
              : <VoiceShortcutHarness />}
    </ToastProvider>
  </StrictMode>,
);
