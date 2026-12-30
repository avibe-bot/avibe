// SCRATCH (the voice lab), never merged. A partner has a voice, and he chooses it: 通讯录 in the shipped views,
// a partner's card with the way to its voice, and the sheet that plays and picks. What a server would keep is
// kept by the page. Every name and sentence here is made up; the four voices are the ones the product speaks with.
// The page that holds this one may hand in, by its address: `sounds` (where the four sentences lie; without it
// nothing sounds and a voice "speaks" for a minute, for the pictures), `speech=off` (no voice hardware),
// `fail=<voice>` (that sentence cannot be loaded), `place=row` (the way as a row under the head), `open=<handle>`
// and `sheet=1` (begin there), and in its fragment `#real=<base64 of JSON>` his own partners: none of it is in
// this file.
import { useEffect, useMemo, useRef, useState } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import { AppShell } from '@/components/AppShell';
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { ContactsPageView, type OwnListRowModel } from '@/components/workbench/contacts/ContactsPageView';
import { FriendCardView } from '@/components/workbench/contacts/FriendCardView';
import { PartnerCardView } from '@/components/workbench/contacts/PartnerCardView';
import { VoiceSheet, type VoiceOption } from '@/components/workbench/contacts/VoiceSheet';
import { buildPartnerListRows, resolvePartnerCardModel } from '@/components/workbench/contacts/contactsModel';
import type { LetterFriend } from '@/components/workbench/letters/friendsApi';
import type { BotCard } from '@/lib/apiClient/types';
import { botDisplayName, type Bot, type BotAvatar } from '@/lib/bots';
import { useIsDesktop } from '@/lib/useIsDesktop';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { bot, type WorkbenchFixtures } from '../../shell/fixtures';
import { teamFixtures } from '../../shell/teamFixtures';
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
const PLACE: 'menu' | 'row' = asked.get('place') === 'row' || FRAME.includes('/row-') ? 'row' : 'menu';

interface CastMember {
  handle: string;
  name: string;
  role: string;
  avatar: BotAvatar | null;
  /** What it wrote about itself; never made up for a real partner. */
  line?: string;
}
/** His own partners, handed in by the page's address. */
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
const MADE_UP: CastMember[] = [
  { handle: 'main', name: '', role: '你的第一联系人：和你商量，替你分派和跟进', avatar: { kind: 'mascot' }, line: '在跟周五的发布清单，还差桌面端的签名' },
  { handle: 'pm', name: '产品经理', role: '需求池整理与优先级', avatar: { kind: 'emoji', emoji: '🧭', hue: 42 }, line: '在整理这周的八场用户访谈' },
  { handle: 'cso', name: '首席安全官', role: '依赖与权限的安全审计，每周汇报', avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 } },
];
const CAST: Bot[] = (REAL ?? MADE_UP).map((each) => ({
  ...bot(each.handle, each.name, each.role, each.avatar),
  ...(each.line ? { line: each.line, line_set_at: ago(3 * HOUR), last_turn_failed: false } : {}),
}));

// A partner on another Avibe of his: it has no voice here. Under his own partners it says that it is made up.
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
  const stop = () => {
    turn.current += 1;
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
    if (audio.current) {
      audio.current.onended = null;
      audio.current.onerror = null;
      audio.current.pause();
    }
    setPlaying(null);
  };
  useEffect(() => stop, []);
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
  return { playing, failed, tap, stop };
}

// ----- The page -----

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
    directory: `/Users/demo/.avibe/bots/${partner.handle}`,
  } as BotCard;
}

function VoiceLab() {
  const { t } = useTranslation();
  const desktop = useIsDesktop();
  const begin = asked.get('open');
  const [open, setOpen] = useState<string | null>(() => begin ?? (desktop ? CAST[0].handle : null));
  const [sheet, setSheet] = useState(() => asked.get('sheet') === '1' && Boolean(begin));
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const player = useVoicePlayer();

  const partner = CAST.find((each) => each.handle === open) ?? null;
  const mainName = t('bots.mainDefaultName');
  const voiceOf = (handle: string) => VOICES.find((each) => each.id === (chosen[handle] ?? DEFAULT_VOICE))!;
  const rows = useMemo(() => buildPartnerListRows(CAST, t, DESIGN_NOW, { includeRole: true }), [t]);

  const closeSheet = (next: boolean) => {
    setSheet(next);
    if (!next) player.stop();
  };

  let detail = null;
  if (partner) {
    const model = resolvePartnerCardModel({ partner, card: emptyCard(partner), canEditSettings: true, canReadWaits: true, canReadRunning: true, t, now: DESIGN_NOW });
    detail = (
      <PartnerCardView
        model={model}
        onBack={desktop ? undefined : () => setOpen(null)}
        onNavigate={() => undefined}
        voice={{ name: voiceOf(partner.handle).name, place: PLACE, onOpen: () => setSheet(true) }}
      />
    );
  } else if (open === OWN_KEY) {
    detail = (
      <FriendCardView
        friend={OWN_FRIEND}
        now={DESIGN_NOW}
        resolveBotName={(handle) => CAST.find((each) => each.handle === handle)?.display_name || (handle === 'main' ? mainName : '')}
        botForHandle={(handle) => CAST.find((each) => each.handle === handle)}
        own={{ avibe: OWN_ROW.avibe, onNotMine: noopAsync, onMine: noopAsync }}
        onBack={desktop ? undefined : () => setOpen(null)}
      />
    );
  }

  const page = (
    <ContactsPageView
      topStrip={desktop ? undefined : <CapabilityTabs />}
      partners={rows}
      ownPartners={[OWN_ROW]}
      onSelectOwn={(row) => setOpen(row.key)}
      waitsRow={null}
      selectedHandle={partner ? partner.handle : null}
      selectedOutsideKey={open === OWN_KEY ? OWN_KEY : null}
      detailOpen={open !== null}
      detail={detail}
      onSelectPartner={(handle) => setOpen(handle)}
      onNavigate={() => undefined}
    />
  );

  return (
    <>
      {desktop ? <DesktopScreen page={page} /> : <div className="px-4 py-2">{page}</div>}
      {partner ? (
        <VoiceSheet
          open={sheet}
          onOpenChange={closeSheet}
          partner={botDisplayName(partner, mainName)}
          voices={VOICES}
          chosen={voiceOf(partner.handle).id}
          playing={player.playing}
          failed={player.failed}
          speech={SPEECH}
          onTap={(id) => {
            setChosen((was) => ({ ...was, [partner.handle]: id }));
            player.tap(id);
          }}
        />
      ) : null}
    </>
  );
}

const fixtures: WorkbenchFixtures = workbenchFixtures(
  { ...(teamFixtures.api as Record<string, unknown>), '/api/config': { ...settingsConfig, language: undefined } },
  { ...teamFixtures, bots: CAST, botStatus: {}, unreadBySession: {}, inboxSessions: [] },
);

const phonePages = () => (
  <Routes>
    <Route element={<AppShell />}>
      <Route path="/contacts" element={<VoiceLab />} />
      <Route path="*" element={<Navigate to="/contacts" replace />} />
    </Route>
  </Routes>
);
const deskPages = () => (
  <Routes>
    <Route path="/contacts" element={<VoiceLab />} />
    <Route path="*" element={<Navigate to="/contacts" replace />} />
  </Routes>
);

const PHONE = { width: 390, height: 844 };
const DESK = { width: 1280, height: 800 };
const MENU = '[data-partner-menu]';
const ENTRY = '[data-partner-voice]';
const ROW = '[data-contacts-door="voice"]';
// The mark lies on a box-less wrapper inside the row: the row itself is what a finger meets.
const rowOf = (handle: string) => `:is(a, button):has([data-contact-handle="${handle}"])`;
const main = rowOf('main');

const lab = (name: string, title: string, size: { width: number; height: number }, click: FrameStep[] = [], more: Partial<FrameSpec> = {}): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route: '/contacts',
  fixtures,
  click: click.length ? click : undefined,
  wait: click.length ? 500 : undefined,
  render: size.width >= 768 ? deskPages : phonePages,
  ...more,
});

const designFrames = frames([
  // To hold: the product. On a phone the list first, on a desktop the main partner's card beside it.
  lab('try', '拿在手里 · 手机', PHONE),
  lab('try-desk', '拿在手里 · 电脑', DESK),
  // The pictures. What differs between them is said by the frame's own address in the page that shows them;
  // here each is reached by the taps a person makes.
  lab('card', '伙伴的名片：和今天一样', PHONE, [main]),
  lab('card-menu', '名片的 ⋯：「它的设置」下面是「声音」，后面是现在的声音', PHONE, [main, MENU]),
  lab('sheet', '点「声音」：四个声音，没选过的时候是默认那个', PHONE, [main, MENU, ENTRY]),
  lab('sheet-speaking', '点一个：它念一句，同时选上', PHONE, [main, MENU, ENTRY, '[data-voice="longanhuan"]']),
  lab('sheet-chosen-menu', '选完再看 ⋯：名字换了', PHONE, [main, MENU, ENTRY, '[data-voice="xunanchuan"]', '[data-voice="xunanchuan"]', '[data-voice-sheet] button:has(.sr-only)', MENU]),
  lab('sheet-failed', '这一句放不出来：选上了，那一行自己说', PHONE, [main, MENU, ENTRY, '[data-voice="xunanchuan"]']),
  lab('sheet-speech-off', '这台电脑还没接语音硬件：最下面那行说，照样能选', PHONE, [main, MENU, ENTRY]),
  lab('row-card', '另一个放法：名片上单独一行（产品伙伴的第一个猜想）', PHONE, [main]),
  lab('row-sheet', '另一个放法：点那一行', PHONE, [main, ROW]),
  lab('own-card-menu', '另一台 Avibe 上的伙伴：⋯ 里没有「声音」', PHONE, [rowOf('own:ow_mini:main'), 'button[aria-label="{t:contacts.mailFriends.card.moreActions}"]']),
  lab('desk-sheet', '电脑 · 点「声音」', DESK, [MENU, ENTRY]),
  lab('desk-speaking', '电脑 · 正在念', DESK, [MENU, ENTRY, '[data-voice="longanfengyue"]']),
]);

export default designFrames;
