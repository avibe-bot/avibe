// 现场, the page of one matter: a Show Page a Bot writes about one thing it runs (here, the 2.5 release),
// built from the same pieces as the board, so the two read as one family. The Bot's own words are few (the
// name, one sentence, the dates ahead); around them sit the live pieces: what waits on the reader about this
// matter (the 「找你」 list, answered right there) and the Sessions working on it, in the board's columns,
// whichever Bot runs them.
// All proposals: the owner has not seen this set.
import { ShowPageRoute } from '@/components/apps/ShowPageRoute';

import { frames, type FrameSpec } from '../../frame';
import { Board, BoardPhone } from '../../kit/board/board';
import { release, releaseLanes } from '../../kit/board/matter';
import { MatterHead } from '../../kit/board/matter-head';
import { AsksList } from '../../kit/board/stack';
import { session } from '../../shell/fixtures';
import { appsFixtures, soloWindow, windowOnly } from '../apps/fixtures';
import { showPages } from '../show-pages/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

import { DRAFT, DRAFT_P } from './fixtures';

const matter = release();
const lanes = releaseLanes();
const name = lanes.find((lane) => lane.bot === matter.by)!.name;

// The list sits in the page, so it is a sheet of the page's glass, not a floating surface.
const asks = (wide: boolean) => (
  <section className="overflow-hidden rounded-3xl bg-linear-to-b from-surface/90 to-surface/70 shadow-live-sheet">
    <AsksList items={matter.asks} total={matter.asks.length} toBoard wide={wide} />
  </section>
);

// Desktop: three bands on the board's own five columns. The Bot's words and the dates; what waits on the
// reader, one line each; the board.
const page = () => (
  <div className="page-glow-console h-full overflow-hidden px-10 py-8 text-foreground">
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-5 px-4.5">
        <MatterHead matter={matter} name={name} />
        {asks(true)}
      </div>
      <Board lanes={lanes} asks={false} counts={false} />
    </div>
  </div>
);

// Phone: one column. The board is one part of the page: its strip, then one column with the next showing.
const pagePhone = () => (
  <div className="page-glow-console h-full overflow-hidden text-foreground">
    <div className="flex flex-col gap-5 px-4 pb-5 pt-5">
      <MatterHead matter={matter} name={name} phone className="px-1.5" />
      {asks(false)}
    </div>
    <BoardPhone lanes={lanes} embedded asks={false} counts={false} />
  </div>
);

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
// of it. The two `page` frames are sized to the iframes: 1230 × 924 in the window, 390 × 795 on the phone.
// The inner frame is a second load of the canvas, which the outer frame's readiness does not see: `wait`
// gives it time.
const inside = (name: string) => `?frame=${encodeURIComponent(`board/matter/${name}`)}&theme=light&lang=zh`;

const designFrames: FrameSpec[] = frames([
  { ...DRAFT, width: 1230, height: 924, name: 'page', title: '一件事的页面 · 桌面 · 三段：它写的那几个字和日期；这件事找你的，一行一件；做这件事的会话，排在看板的五列上', render: page },
  { ...DRAFT_P, height: 795, name: 'page-phone', title: '一件事的页面 · 手机 · 同样三块，一列往下排；看板是页面里的一段，下一列露个头', render: pagePhone },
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
