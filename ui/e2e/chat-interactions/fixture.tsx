import { useRef } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';

import { MessageRow } from '../../src/components/workbench/ChatPage';
import { Composer } from '../../src/components/workbench/Composer';
import { HARNESS_GROUP_RAIL, HarnessGroup } from '../../src/components/workbench/HarnessGroup';
import { SelectionQuoteToolbar } from '../../src/components/workbench/SelectionQuoteToolbar';
import { AttachmentDownloadAnchor, AttachmentDownloads } from '../../src/components/ui/attachment-downloads';
import { FileCard } from '../../src/components/ui/file-card';
import { ChatImage } from '../../src/components/ui/chat-image';
import type { WorkbenchMessage, WorkbenchSession } from '../../src/context/ApiContext';
import { BotsContext, type BotsState } from '../../src/context/BotsContext';
import { InstanceAuthorizationContext } from '../../src/context/InstanceAuthorizationContext';
import { ToastContext } from '../../src/context/ToastContext';
import { DENIED_INSTANCE_CAPABILITIES } from '../../src/lib/sessionInfo';
import '../../src/i18n';
import '../../src/index.css';
import { loadDeferredParts } from '../../src/components/deferredParts';

const session = { id: 'interaction-fixture', metadata: {} } as WorkbenchSession;
const message = {
  id: 'answer', session_id: session.id, author: 'agent', source: 'agent', type: 'result',
  text: 'Use **bold 中文** now.\n\nSecond paragraph 🌱.', content: {}, metadata: {},
} as WorkbenchMessage;
const notice = {
  ...message, id: 'notice', type: 'notify', text: 'Model connection interrupted.',
  metadata: { event: 'backend_failure', failure_id: 'failure', turn_id: 'turn_0123456789abcdef0123456789abcdef' },
} as WorkbenchMessage;
const harness = (id: string, text: string) => ({
  ...message, id, author: 'harness', source: 'harness', type: 'harness', author_name: 'agent_run', text,
  source_session_id: 'ses_source', source_session_title: 'Vault sandbox Taproot signing and boundary audit',
} as WorkbenchMessage);
// Long one-line previews, as Agent callbacks usually are: the chip must truncate
// inside its row rather than size itself to the text.
const callbacks = [
  harness('callback-1', 'Implementation incorporates shared packaged JSON schema validation for every signing path.'),
  harness('callback-2', 'Progress: both source boundaries implemented; 27 focused tests pass and the browser suite is next.'),
];
const noop = () => {};

const mentionBot = {
  handle: 'product',
  display_name: '产品伙伴',
  avatar: { kind: 'emoji' as const, emoji: '🧭', hue: 165 },
  role: 'Product partner',
  agent_name: 'product',
  session_id: 'ses_product',
  builtin: false,
  hide_details: true,
};

const mentionBotsState: BotsState = {
  enabled: true,
  bots: [mentionBot],
  loaded: true,
  listed: true,
  mainBot: null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: (sessionId) => (sessionId === 'ses_product' ? mentionBot : undefined),
  botForAgent: () => undefined,
  botForHandle: (handle) => (handle === 'product' ? mentionBot : undefined),
  displayName: (bot) => bot.display_name || bot.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => false,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

const mentionMessage = {
  ...message,
  id: 'mentions',
  text: [
    '### 本轮进度 #<sesw34zgzgcvp>',
    '',
    'ACP 的设计图已经派给 Gemini（#Any ACP Agent design frames），由 @产品伙伴 与 @vibey 联合复核。',
    '',
    'ACP 的设计图已经派给 Gemini（#<sesacpdesign1>），由 @<bot:product> 与 @<agent:vibey> 联合复核。',
    '',
    '- 会话链接：#<seslongtitle1>',
    '- **重点跟进 #<sesw34zgzgcvp> 与 @<bot:product>（@<agent:vibey>）的回归结果**',
  ].join('\n'),
  content: {
    references: [
      { kind: 'session', session_id: 'sesw34zgzgcvp', title: '登录跳转修复', openable: true },
      { kind: 'session', session_id: 'sesacpdesign1', title: 'Any ACP Agent design frames', openable: true },
      { kind: 'session', session_id: 'seslongtitle1', title: 'Fix Chat disclosure flash and ActivityGroup collapse', openable: true },
      { kind: 'bot', handle: 'product', display_name: '产品伙伴' },
      { kind: 'agent', name: 'vibey' },
    ],
  },
} as WorkbenchMessage;

function MentionRows() {
  const fontSize = Number(new URLSearchParams(location.search).get('fontSize')) || 14;
  return (
    <BotsContext.Provider value={mentionBotsState}>
      <MessageRow message={mentionMessage} session={session} messageFontSize={fontSize} />
    </BotsContext.Provider>
  );
}

// A lone Harness row, then a group both collapsed and expanded, its members on
// the rail exactly as the Transcript draws them.
function HarnessRows() {
  return (
    <div className="flex flex-col gap-3">
      <MessageRow message={callbacks[0]} session={session} messageFontSize={14} />
      <HarnessGroup groupKey="collapsed" members={callbacks} expanded={false} onToggle={noop} />
      <HarnessGroup groupKey="expanded" members={callbacks} expanded onToggle={noop} />
      {callbacks.map((member) => (
        <div key={member.id} className={HARNESS_GROUP_RAIL}>
          <MessageRow message={member} session={session} messageFontSize={14} />
        </div>
      ))}
    </div>
  );
}

// The chat composer with a restored draft. ``?composer=refuse``: the send is refused.
// Each send is recorded on ``window.__sends``.
function ComposerCase({ refuse }: { refuse: boolean }) {
  return (
    <div className="fixed inset-x-0 bottom-0 p-4">
      <Composer
        sessionId={session.id}
        initialDraft="hello"
        busy={new URLSearchParams(location.search).has('busy')}
        onSearchAgents={async () => []}
        onSearchSessions={async () => []}
        onSend={async (text) => {
          const sends = ((window as unknown as { __sends?: string[] }).__sends ??= []);
          sends.push(text);
          return refuse ? false : undefined;
        }}
      />
    </div>
  );
}

export function Fixture() {
  const containerRef = useRef<HTMLDivElement>(null);
  const params = new URLSearchParams(location.search);
  const failure = params.has('failure');
  if (params.has('downloads')) return (
    <AttachmentDownloads>{(stack) => (
      <div className="flex h-dvh flex-col bg-background text-foreground">
        <div className="flex flex-1 flex-col items-start gap-2 p-4">
          <FileCard href="/api/media/known">known.zip</FileCard>
          <FileCard href="/api/media/unknown">unknown.zip</FileCard>
          <FileCard href="/api/media/large">large.zip</FileCard>
          <ChatImage src="/api/media/image" alt="An image" />
        </div>
        <AttachmentDownloadAnchor stack={stack}>
          <div className="p-4" data-fixture-composer>
            <Composer sessionId={session.id} layout="stacked" onSend={noop} />
          </div>
        </AttachmentDownloadAnchor>
      </div>
    )}</AttachmentDownloads>
  );
  if (params.has('composer')) return <ComposerCase refuse={params.get('composer') === 'refuse'} />;
  return (
    <div ref={containerRef} className="h-dvh overflow-y-auto bg-background px-4 py-32 text-foreground">
      {params.has('harness') ? (
        <HarnessRows />
      ) : params.has('mentions') ? (
        <MentionRows />
      ) : (
        <MessageRow message={failure ? notice : message} session={session} messageFontSize={14} />
      )}
      <SelectionQuoteToolbar containerRef={containerRef} onQuote={noop} />
    </div>
  );
}

// The app loads these with the chat page and the first-screen prefetch.
await loadDeferredParts();
createRoot(document.getElementById('root')!).render(
  <MemoryRouter>
    <ToastContext.Provider value={{ showToast: noop }}>
      <InstanceAuthorizationContext.Provider value={{
        remote: false, instanceKind: 'personal', instanceRole: 'owner',
        capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_manage_instance: true },
      }}>
        <Fixture />
      </InstanceAuthorizationContext.Provider>
    </ToastContext.Provider>
  </MemoryRouter>,
);
