// SCRATCH (the voice lab), never merged. A partner has a voice, and he chooses it: the first row of 「它的设置」
// (`/agents?agent=<name>`), and the sheet that plays and picks. On a phone the shipped settings page of a
// partner, reached as today (通讯录, its card, ⋯, 它的设置); in the window the same page beside 智能. What a
// server would keep is kept by the page. Every name and sentence here is made up; the four voices are the ones
// the product speaks with.
// The page that holds this one may hand in, by its address: `sounds` (where the four sentences lie; without it
// nothing sounds and a voice "speaks" for a minute, for the pictures), `speech=off` (no voice hardware),
// `fail=<voice>` (that sentence cannot be loaded), `nosave=<voice>` (that choice cannot be saved), and in its
// fragment `#real=<base64 of JSON>` his own partners as they are: none of it is in this file.
import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Navigate, Route, Routes, useLocation, useNavigate, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { AppShell } from '@/components/AppShell';
import { PartnerAgentDetail } from '@/components/workbench/AgentsPage';
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { PartnerVoiceContext } from '@/components/workbench/bots/partnerVoice';
import { ContactsPageView, type OwnListRowModel } from '@/components/workbench/contacts/ContactsPageView';
import { FriendCardView } from '@/components/workbench/contacts/FriendCardView';
import { PartnerCardView } from '@/components/workbench/contacts/PartnerCardView';
import { VoiceSheet, type VoiceOption } from '@/components/workbench/contacts/VoiceSheet';
import { buildPartnerListRows, resolvePartnerCardModel } from '@/components/workbench/contacts/contactsModel';
import type { LetterFriend } from '@/components/workbench/letters/friendsApi';
import type { VibeAgentFull } from '@/context/ApiContext';
import type { BotCard } from '@/lib/apiClient/types';
import { botDisplayName, type Bot, type BotAvatar, type BotRooms } from '@/lib/bots';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { team, teamFixtures } from '../../shell/teamFixtures';
import { IntelligenceScene } from '../abilities/IntelligenceScene';
import { detailFixtures, NOW as INTELLIGENCE_NOW, OPUS, sceneDefaults } from '../abilities/intelligence.design';
import { agentBrief } from '../agents/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

// ----- The voices -----

const VOICES: readonly VoiceOption[] = [
  { id: 'longanhuan', name: '龙安欢', words: '女声，开朗' },
  { id: 'longanlingxin', name: '龙安灵心', words: '女声，温柔', isDefault: true },
  { id: 'longanfengyue', name: '龙安风悦', words: '女声，平稳自然' },
  { id: 'xunanchuan', name: '许南川', words: '男声，有磁性' },
];
const DEFAULT_VOICE = VOICES.find((each) => each.isDefault)!.id;

// ----- What the page around says -----

const asked = typeof window === 'undefined' ? new URLSearchParams() : new URLSearchParams(window.location.search);
// A picture says its case by its own name, since nothing can be added to a picture's address.
const FRAME = asked.get('frame') ?? '';
const SOUNDS = asked.get('sounds');
const SPEECH = asked.get('speech') !== 'off' && !FRAME.endsWith('-speech-off');
const FAILS = asked.get('fail') ?? (FRAME.endsWith('-failed') ? 'xunanchuan' : null);
const NOT_SAVED = asked.get('nosave') ?? (FRAME.endsWith('-unsaved') ? 'longanfengyue' : null);

interface CastMember {
  handle: string;
  name: string;
  role: string;
  avatar: BotAvatar | null;
  /** What it wrote about itself; never made up for a real partner. */
  line?: string;
  model: string;
  effort: string | null;
  /** Its own instructions, if it has any. */
  prompt: string | null;
  rooms: BotRooms;
  directory: string;
}
/** His own partners as they are, handed in by the page's address. */
function handedIn(): CastMember[] | null {
  const hash = typeof window === 'undefined' ? '' : window.location.hash;
  const packed = hash.startsWith('#real=') ? hash.slice(6) : '';
  if (!packed) return null;
  try {
    const bytes = Uint8Array.from(atob(packed.replace(/-/g, '+').replace(/_/g, '/')), (each) => each.charCodeAt(0));
    const read = JSON.parse(new TextDecoder().decode(bytes)) as { cast?: CastMember[] };
    return Array.isArray(read.cast) && read.cast.length > 0 ? read.cast : null;
  } catch {
    return null;
  }
}
const REAL = handedIn();
const HOUR = 60 * 60_000;
const ago = (ms: number) => new Date(DESIGN_NOW - ms).toISOString();
const home = (handle: string) => `/Users/demo/.avibe/bots/${handle}`;
const MADE_UP: CastMember[] = [
  { handle: 'main', name: '', role: '你的第一联系人：和你商量，替你分派和跟进', avatar: { kind: 'mascot' }, line: '在跟周五的发布清单，还差桌面端的签名', model: OPUS, effort: 'high', prompt: null, rooms: { groups: 1, direct: 0 }, directory: home('main') },
  { handle: 'pm', name: '产品经理', role: '需求池整理与优先级', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 }, line: '在整理这周的八场用户访谈', model: OPUS, effort: 'medium', prompt: '你负责需求池：每周一整理一次，先列用户说了三次以上的。', rooms: { groups: 0, direct: 0 }, directory: home('pm') },
  { handle: 'cso', name: '首席安全官', role: '依赖与权限的安全审计，每周汇报', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 }, model: OPUS, effort: 'high', prompt: '你负责依赖与权限的安全审计。每周一汇报一次：先列高危，再列建议。', rooms: { groups: 2, direct: 1 }, directory: home('cso') },
];
const MEMBERS = REAL ?? MADE_UP;
const CAST: Bot[] = MEMBERS.map((each) => ({
  ...bot(each.handle, each.name, each.role, each.avatar),
  rooms: each.rooms,
  ...(each.line ? { line: each.line, line_set_at: ago(3 * HOUR), last_turn_failed: false } : {}),
}));
const fullAgent = (each: CastMember): VibeAgentFull => {
  const main = each.handle === 'main';
  return {
    ...agentBrief(each.handle, 'vibey', {
      model: each.model,
      reasoning_effort: each.effort,
      speed: null,
      description: each.role || null,
      source: main ? 'builtin' : 'user',
      bot: { handle: each.handle, display_name: each.name, builtin: main },
    }),
    system_prompt: each.prompt,
    metadata: main ? { builtin_bot: 'main' } : {},
    created_at: ago(40 * 24 * HOUR),
  };
};

// A partner on another Avibe of his: it has no settings here, so no voice. Under his own partners it says that
// it is made up.
const OWN_KEY = 'own:ow_mini:main';
const OWN_ROW: OwnListRowModel = REAL
  ? { key: OWN_KEY, title: '演示伙伴', avibe: 'demo-mini', line: '编的：它在你的另一台 Avibe 上' }
  : { key: OWN_KEY, title: '实验室伙伴', avibe: 'harbor-mini', line: '和歪比来往 · 3 小时前' };
const OWN_FRIEND: LetterFriend = {
  id: 'ow_mini',
  avibe: OWN_ROW.avibe,
  address: `main@${OWN_ROW.avibe}`,
  name: OWN_ROW.title,
  named: false,
  remark: null,
  since: ago(30 * HOUR),
  key_since: ago(30 * HOUR),
  added_by: { kind: 'them', bot: null },
  state: 'friend',
  key_changed: null,
  same_owner: true,
  same_owner_claim: true,
  with: REAL ? [] : [{ bot: 'main', name: '', letters: 3, last: ago(3 * HOUR) }],
  last: REAL ? null : ago(3 * HOUR),
};
const noopAsync = async () => ({ ok: true as const, data: undefined as never });

// ----- The sound -----

/** One voice at a time. A tap on the one that speaks stops it; any other tap speaks that one. */
function useVoicePlayer() {
  const [playing, setPlaying] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  const timer = useRef<number | null>(null);
  // Which tap a sound belongs to: what an earlier one reports later (it was cut off) is not this one's failure.
  const turn = useRef(0);
  const stop = useCallback(() => {
    turn.current += 1;
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
    if (audio.current) {
      audio.current.onended = null;
      audio.current.onerror = null;
      audio.current.pause();
    }
    setPlaying(null);
  }, []);
  useEffect(() => stop, [stop]);
  const tap = (id: string) => {
    if (playing === id) {
      stop();
      return;
    }
    stop();
    const mine = turn.current;
    setFailed(null);
    if (FAILS === id) {
      setFailed(id);
      return;
    }
    // The bars begin with the finger, the sound a moment later.
    setPlaying(id);
    if (!SOUNDS) {
      timer.current = window.setTimeout(() => setPlaying(null), 60_000);
      return;
    }
    const sound = audio.current ?? new Audio();
    audio.current = sound;
    const broke = () => {
      if (turn.current !== mine) return;
      setPlaying(null);
      setFailed(id);
    };
    sound.onended = () => {
      if (turn.current === mine) setPlaying(null);
    };
    sound.onerror = broke;
    sound.src = `${SOUNDS}${id}_02_weather.mp3`;
    void sound.play().catch(broke);
  };
  return { playing, failed, tap, stop, forget: () => setFailed(null) };
}

// ----- Who has which voice, and the sheet -----

/** Holds what a server would: each partner's voice. Its settings page asks here for the row, and the sheet is
 *  drawn here, once, over whichever page opened it. */
function VoiceHome({ children, begin = null }: { children: ReactNode; begin?: string | null }) {
  const { t } = useTranslation();
  const [chosen, setChosen] = useState<Record<string, string>>({});
  // Whose sheet, and whether it stands open: closed, it stays whose it was until it has left.
  const [sheetFor, setSheetFor] = useState<string | null>(begin);
  const [sheetOpen, setSheetOpen] = useState(Boolean(begin));
  const [unsaved, setUnsaved] = useState<string | null>(null);
  const saving = useRef<number | null>(null);
  const player = useVoicePlayer();
  const mainName = t('bots.mainDefaultName');

  const entryOf = useCallback(
    (handle: string) => {
      const known = [...CAST, ...team].some((each) => each.handle === handle);
      if (!known) return null;
      const voice = VOICES.find((each) => each.id === (chosen[handle] ?? DEFAULT_VOICE))!;
      return {
        name: voice.name,
        onOpen: () => {
          setSheetFor(handle);
          setSheetOpen(true);
        },
      };
    },
    [chosen],
  );
  const partner = [...CAST, ...team].find((each) => each.handle === sheetFor) ?? null;
  const inForce = partner ? chosen[partner.handle] ?? DEFAULT_VOICE : DEFAULT_VOICE;

  const settle = () => {
    if (saving.current !== null) window.clearTimeout(saving.current);
    saving.current = null;
  };
  const tap = (id: string) => {
    if (!partner) return;
    const handle = partner.handle;
    settle();
    setUnsaved(null);
    // A tap on the one that speaks only stops it. Any other tap chooses at once; where the server would refuse,
    // the mark goes back a moment later and the row says so.
    if (player.playing !== id) {
      const before = inForce;
      setChosen((was) => ({ ...was, [handle]: id }));
      if (NOT_SAVED === id) {
        saving.current = window.setTimeout(() => {
          setChosen((was) => ({ ...was, [handle]: before }));
          setUnsaved(id);
        }, 700);
      }
    }
    player.tap(id);
  };

  return (
    <PartnerVoiceContext.Provider value={entryOf}>
      {children}
      {partner ? (
        <VoiceSheet
          open={sheetOpen}
          onOpenChange={(next) => {
            if (next) return;
            settle();
            setUnsaved(null);
            player.stop();
            player.forget();
            setSheetOpen(false);
          }}
          partner={botDisplayName(partner, mainName)}
          voices={VOICES}
          chosen={inForce}
          playing={player.playing}
          failed={player.failed}
          unsaved={unsaved}
          speech={SPEECH}
          onTap={tap}
        />
      ) : null}
    </PartnerVoiceContext.Provider>
  );
}

// ----- The phone: 通讯录, a card, and 「它的设置」 -----

function emptyCard(partner: Bot): BotCard {
  return {
    handle: partner.handle,
    session_id: partner.session_id,
    when: null,
    line: partner.line ?? null,
    line_set_at: partner.line_set_at ?? null,
    last_turn_failed: false,
    last_turn_error: null,
    waits: [],
    wait_count: 0,
    running_count: 0,
    directory: MEMBERS.find((each) => each.handle === partner.handle)?.directory ?? home(partner.handle),
  } as BotCard;
}

// Where he last stood: a door that leads out of the lab (a chat, the files, Settings) brings him back here.
let lastStood = '/contacts';
function Stood() {
  const location = useLocation();
  useEffect(() => {
    lastStood = `${location.pathname}${location.search}`;
  }, [location]);
  return null;
}

function Book() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const open = params.get('card');
  const partner = CAST.find((each) => each.handle === open) ?? null;
  const mainName = t('bots.mainDefaultName');
  const rows = useMemo(() => buildPartnerListRows(CAST, t, DESIGN_NOW, { includeRole: true }), [t]);
  const back = () => navigate('/contacts');

  let detail = null;
  if (partner) {
    const model = resolvePartnerCardModel({ partner, card: emptyCard(partner), canEditSettings: true, canReadWaits: true, canReadRunning: true, t, now: DESIGN_NOW });
    detail = <PartnerCardView model={model} onBack={back} onNavigate={(href) => navigate(href)} />;
  } else if (open === OWN_KEY) {
    detail = (
      <FriendCardView
        friend={OWN_FRIEND}
        now={DESIGN_NOW}
        resolveBotName={(handle) => CAST.find((each) => each.handle === handle)?.display_name || (handle === 'main' ? mainName : '')}
        botForHandle={(handle) => CAST.find((each) => each.handle === handle)}
        own={{ avibe: OWN_ROW.avibe, onNotMine: noopAsync, onMine: noopAsync }}
        onBack={back}
      />
    );
  }
  return (
    <>
      <Stood />
      <ContactsPageView
        topStrip={<CapabilityTabs />}
        partners={rows}
        ownPartners={[OWN_ROW]}
        onSelectOwn={(row) => navigate(`/contacts?card=${encodeURIComponent(row.key)}`)}
        waitsRow={null}
        selectedHandle={partner ? partner.handle : null}
        selectedOutsideKey={open === OWN_KEY ? OWN_KEY : null}
        detailOpen={detail !== null}
        detail={detail}
        onSelectPartner={(handle) => navigate(`/contacts?card=${encodeURIComponent(handle)}`)}
        onNavigate={(href) => navigate(href)}
      />
    </>
  );
}

/** 「它的设置」 as the product shows it on a phone: a page of its own, one level down. Closing it leads to the
 *  partner's card, where its ⋯ leads back here. */
function Settings() {
  const navigate = useNavigate();
  const [params] = useSearchParams();
  const name = params.get('agent');
  const partner = CAST.find((each) => each.agent_name === name) ?? null;
  if (!partner || !name) return <Navigate to="/contacts" replace />;
  return (
    <>
      <Stood />
      <PartnerAgentDetail key={name} agentName={name} phone onClose={() => navigate(`/contacts?card=${encodeURIComponent(partner.handle)}`)} />
    </>
  );
}

function Elsewhere() {
  return <Navigate to={lastStood} replace />;
}

const phonePages = () => (
  <VoiceHome begin={asked.get('sheet')}>
    <Routes>
      <Route element={<AppShell />}>
        <Route path="/contacts" element={<Book />} />
        <Route path="/agents" element={<Settings />} />
        <Route path="*" element={<Elsewhere />} />
      </Route>
    </Routes>
  </VoiceHome>
);

const efforts = ['low', 'medium', 'high', 'xhigh'];
const models = [...new Set(MEMBERS.map((each) => each.model))];
const phoneFixtures: WorkbenchFixtures = workbenchFixtures(
  {
    ...(teamFixtures.api as Record<string, unknown>),
    '/api/config': { ...settingsConfig, language: undefined, platform: 'slack', platforms: { enabled: ['slack'] }, slack: { has_bot_token: true } },
    '/api/session': { remote: false },
    '/api/models/agents/vibey/models': {
      ok: true,
      agent: { backend: 'vibey', mode: 'hub', catalog_models: models.map((id) => ({ id, display_name: id === OPUS ? 'Claude Opus 5.6' : id, routeable: true, supports_reasoning: true, reasoning_efforts: efforts })) },
    },
    '/api/vibey/models': {
      ok: true,
      models,
      model_labels: { [OPUS]: 'Claude Opus 5.6' },
      reasoning_options: Object.fromEntries(models.map((id) => [id, efforts.map((value) => ({ value, label: value }))])),
    },
    ...Object.fromEntries(MEMBERS.map((each) => [`/api/agents/${each.handle}`, { ok: true, default_agent_name: 'vibey', agent: fullAgent(each) }])),
    ...Object.fromEntries(
      MEMBERS.map((each, index) => [
        `/api/bots/${each.handle}/card`,
        { ok: true, card: { handle: each.handle, session_id: CAST[index].session_id, directory: each.directory, rooms: each.rooms, running_count: 0, wait_count: 0, waits: [] } },
      ]),
    ),
  },
  { ...teamFixtures, bots: CAST, botStatus: {}, unreadBySession: {}, inboxSessions: [] },
);

// ----- The window: the same page beside 智能, on the design cast -----

const deskMain: VibeAgentFull = {
  ...agentBrief('main', 'vibey', {
    model: OPUS,
    reasoning_effort: 'high',
    speed: null,
    description: team[0].role || null,
    source: 'builtin',
    bot: { handle: 'main', display_name: '', builtin: true },
  }),
  system_prompt: null,
  metadata: { builtin_bot: 'main' },
  created_at: new Date(INTELLIGENCE_NOW - 40 * 24 * HOUR).toISOString(),
};
const deskPages = () => (
  <VoiceHome begin={asked.get('sheet')}>
    <DesktopScreen page={<IntelligenceScene {...sceneDefaults} wide selectedHandle="main" selectedAgent={deskMain} />} />
  </VoiceHome>
);

// ----- The frames -----

const PHONE = { width: 390, height: 844 };
const TALL = { width: 390, height: 1100 };
const DESK = { width: 1280, height: 800 };
const SETTINGS = '/agents?agent=main';
const ENTRY = '[data-partner-voice]';
const CLOSE = '[data-voice-sheet] button:has(.sr-only)';
// The mark lies on a box-less wrapper inside the row: the row itself is what a finger meets.
const rowOf = (handle: string) => `:is(a, button):has([data-contact-handle="${handle}"])`;
const voice = (id: string) => `[data-voice="${id}"]`;

const phone = (name: string, title: string, size: { width: number; height: number }, route: string, click: FrameStep[] = [], more: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route,
  fixtures: phoneFixtures,
  click: click.length ? click : undefined,
  wait: click.length ? 500 : undefined,
  render: phonePages,
  ...more,
});
const desk = (name: string, title: string, click: FrameStep[] = []): FrameSpec => ({
  name,
  title,
  ...DESK,
  status: 'proposed',
  route: '/agents',
  fixtures: detailFixtures,
  click: click.length ? click : undefined,
  wait: click.length ? 500 : undefined,
  render: deskPages,
});

const designFrames = frames([
  // To hold: the product. On a phone 「它的设置」 of the main partner, one tap from its voice.
  phone('try', '拿在手里 · 手机：主伙伴的「它的设置」', PHONE, SETTINGS),
  desk('try-desk', '拿在手里 · 电脑：智能旁边，同一页'),
  // The pictures, each reached by the taps a person makes.
  phone('card-menu', '怎么到这里：名片的 ⋯ 里还是只有「它的设置」', PHONE, '/contacts?card=main', ['[data-partner-menu]']),
  phone('settings', '「它的设置」：三行里的第一行是「声音」，后面是现在的声音', TALL, SETTINGS),
  phone('sheet', '点「声音」：四个声音，没选过的时候是默认那个', TALL, SETTINGS, [ENTRY]),
  phone('sheet-speaking', '点一个：它念一句，同时选上', TALL, SETTINGS, [ENTRY, voice('longanhuan')]),
  phone('settings-chosen', '关掉：那一行换成了新名字', TALL, SETTINGS, [ENTRY, voice('xunanchuan'), voice('xunanchuan'), CLOSE]),
  phone('sheet-failed', '这一句放不出来：选上了，那一行自己说', TALL, SETTINGS, [ENTRY, voice('xunanchuan')]),
  phone('sheet-unsaved', '没有存上：对勾回到原来那个，那一行自己说', TALL, SETTINGS, [ENTRY, voice('longanfengyue')], { wait: 1200 }),
  phone('sheet-speech-off', '这台电脑还没接语音硬件：最下面那行说，照样能选', TALL, SETTINGS, [ENTRY]),
  phone('own-card', '另一台 Avibe 上的伙伴：名片上没有 ⋯，没有「它的设置」，也就没有「声音」', PHONE, '/contacts', [rowOf('own:ow_mini:main')]),
  desk('desk-settings', '电脑 · 智能旁边的「它的设置」'),
  desk('desk-sheet', '电脑 · 点「声音」', [ENTRY]),
  desk('desk-speaking', '电脑 · 正在念', [ENTRY, voice('longanfengyue')]),
]);

export default designFrames;
