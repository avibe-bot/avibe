// 现场, the page of one matter: a Show Page a Bot writes about one thing it runs (here, the 2.5 release),
// built from the same pieces as the board, so the two read as one family. The Bot's own words are few (the
// name, one sentence, the dates ahead); around them sit the live pieces: the asks about this matter (the
// 「找你」 list, once, answered and cleared right there) and the Sessions working on it, in the board's four
// columns, whichever Bot runs them. No ask appears twice: the Session that has stopped for the reader is a
// card under 等待中 with the warm dot and 「找你」, and its ask is in the list above.
// All proposals: the owner could not read the earlier page (the list above and a 等你 column below showed
// one thing twice under two words); he has not seen this one.
import { ShowPageRoute } from '@/components/apps/ShowPageRoute';

import { frames, type FrameSpec } from '../../frame';
import { Board, BoardPhone } from '../../kit/board/board';
import type { Lang } from '../../kit/board/copy';
import { release, releaseLanes } from '../../kit/board/matter';
import { MatterHead } from '../../kit/board/matter-head';
import { AsksList } from '../../kit/board/stack';
import { quietLanes } from '../../kit/board/sessions';
import { session } from '../../shell/fixtures';
import { appsFixtures, soloWindow, windowOnly } from '../apps/fixtures';
import { showPages } from '../show-pages/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

import { DRAFT, DRAFT_P } from './fixtures';

const matter = release();

// The list sits in the page, so it is a sheet of the page's glass, not a floating surface. It is everyone's
// list for this matter: a row says which Bot.
// Desktop: three bands on the board's own four columns. The Bot's words and the dates; the asks; the board.
// Phone: one column. The board is one part of the page: its strip, then one column with the next showing.
// `quiet`: nothing is listed for the reader about this matter, so the band is absent.
const view = (phone: boolean, lang: Lang = 'zh', quiet = false) => {
  const it = release(lang);
  const lanes = releaseLanes(lang, quiet ? quietLanes(lang) : undefined);
  const names = Object.fromEntries(lanes.map((lane) => [lane.bot, lane.name]));
  const head = <MatterHead matter={it} name={names[it.by]} lang={lang} phone={phone} className={phone ? 'px-1.5' : undefined} />;
  const asks = !quiet && (
    <section className="overflow-hidden rounded-3xl bg-linear-to-b from-surface/90 to-surface/70 shadow-live-sheet">
      <AsksList asks={it.asks} names={names} toBoard lang={lang} phone={phone} />
    </section>
  );
  if (phone) {
    return () => (
      <div className="page-glow-console h-full overflow-hidden text-foreground">
        <div className="flex flex-col gap-5 px-4 pb-5 pt-5">
          {head}
          {asks}
        </div>
        <BoardPhone lanes={lanes} lang={lang} embedded asks={false} counts={false} />
      </div>
    );
  }
  return () => (
    <div className="page-glow-console h-full overflow-hidden px-10 py-8 text-foreground">
      <div className="flex flex-col gap-6">
        <div className="flex flex-col gap-5 px-4.5">
          {head}
          {asks}
        </div>
        <Board lanes={lanes} lang={lang} asks={false} counts={false} />
      </div>
    </div>
  );
};

const sid = 'ses_release_25';
const shown = { ...showPages[1], session_id: sid, title: matter.title, agent: 'pm', path: `/Users/demo/.avibe/show/${sid}`, active_url: `http://127.0.0.1:5123/apps/show/${sid}`, private_url: `http://127.0.0.1:5123/apps/show/${sid}` };
const access = { ok: true, mode: 'personal', ownership_status: 'unmanaged', instance_id: null, organization_id: null, policy_organization_id: null, access_level: 'owner', group_ids: [], policy_revision: null, last_applied_control_plane_revision: null, can_use: true, can_manage: true, can_publish_public: true };
const hostApi = (content: string) => ({
  [`/api/sessions/${sid}`]: session(sid, 'proj_avibe', shown.title ?? ''),
  [`/show/${sid}/`]: content,
  [`/api/show-pages/${sid}`]: shown,
  [`/api/show-pages/${sid}/access`]: access,
  [`/api/show-pages/${sid}/access-settings/read`]: { show_access: { page_id: sid, access_mode: shown.access_mode, share_id: shown.share_id, revision: shown.access_revision, normalized_emails: [], entries: [] } },
});
// The shipped hosts draw the page in an iframe, as the product does; here that iframe opens the page's own
// frame from this canvas (`?frame=<id>`), so the page inside the window is the drawing above, not a picture
// of it. The iframes are 1230 × 924 in the window and 390 × 795 on the phone, so they show the top of the
// page (it scrolls); the `page` frames are drawn taller, to show all of it.
// The inner frame is a second load of the canvas, which the outer frame's readiness does not see: `wait`
// gives it time. It is loaded in the theme the outer frame is drawn in.
const theme = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('theme') === 'dark' ? 'dark' : 'light';
const inside = (name: string) => `?frame=${encodeURIComponent(`board/matter/${name}`)}&theme=${theme}&lang=zh`;

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, width: 1230, height: 1200, name: 'page', title: '一件事的页面 · 桌面 · 三段：它写的那几个字和日期；这件事找你的（只出现这一次），按急缓分段；做这件事的会话，排在现场的四列上', render: view(false) },
  { ...DRAFT_P, height: 1340, name: 'page-phone', title: '一件事的页面 · 手机 · 同样三块，一列往下排；现场是页面里的一段，下一列露个头', render: view(true) },
  { ...DRAFT, width: 1230, height: 740, name: 'page-quiet', title: '一件事的页面 · 桌面 · 这件事没有事找你：没有「找你」那一段', render: view(false, 'zh', true) },
  { ...DRAFT_P, height: 795, name: 'page-phone-quiet', title: '一件事的页面 · 手机 · 这件事没有事找你', render: view(true, 'zh', true) },
  { ...DRAFT, width: 1230, height: 1200, name: 'page-en', title: '一件事的页面 · 桌面 · 英文（只为看版式）', render: view(false, 'en') },
  { ...DRAFT_P, height: 1500, name: 'page-phone-en', title: '一件事的页面 · 手机 · 英文', render: view(true, 'en') },
  {
    ...DRAFT,
    width: 1280,
    height: 1010,
    name: 'window',
    title: '一件事的页面 · 桌面 · 在 Show Page 的窗口里（窗口是现在的样子，页面是上面那一张）',
    fixtures: appsFixtures(hostApi(inside('page')), { storage: soloWindow('showpage', 1280, 1010, { title: shown.title ?? '', params: { sessionId: sid, title: shown.title } }) }),
    wait: 3000,
    render: windowOnly,
  },
  {
    ...DRAFT_P,
    name: 'phone',
    title: '一件事的页面 · 手机 · 在 Show Page 里',
    route: `/apps/show/${sid}`,
    fixtures: workbenchFixtures(hostApi(inside('page-phone'))),
    wait: 3000,
    render: phoneShell('/apps/show/:sessionId', <ShowPageRoute />),
  },
]);

export default designFrames;
