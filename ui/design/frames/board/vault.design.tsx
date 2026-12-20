// 现场, a request to the Vault as something that waits on the reader (找你). It is not a message with an
// envelope, yet nothing is more certainly stopped for them: an Agent asked to use, sign with, delete or be
// given a secret, and the request waits for their approval until it expires.
// It is a row like any other, in 停着等, and the newest there, so it leads: the shipped word for its type and
// the secret's name; under it the Session that asked and when the request expires; one button, 审阅 (填写
// when a secret is to be given), with a fingerprint when approving takes the Passkey. It has no ×: only
// approving, denying or expiry end it. The button opens the shipped approval dialog (`open-*`).
// It counts in 「还有 N 件」 and 「N 件找你」 and is a warm line on the summary. Its Session's card says
// 「找你」 but is not drawn as stopped: an Agent may go on with other work while its request waits.
// A request from a Session in no Bot's lane (a Session of no Bot, the command line) has no strip to sit
// under: the summary ends in one more strip, 「其他会话」, and the open board in one more lane (`board-*`),
// named instead of faced and without a sentence. Those Sessions have a state like any other, so they have
// dots and cards; they have usually written no self-description, so a card is its title alone.
// All proposals: the owner has not seen any of this.
import type { VaultRequest } from '@/context/ApiContext';
import { VaultApprovalDialog } from '@/components/ui/vault-approval-dialog';

import { frames, type FrameSpec } from '../../frame';
import { type Ask, listed, withVault } from '../../kit/board/asks';
import { BoardPhone, LivePage } from '../../kit/board/board';
import type { BotKey } from '../../kit/board/cases';
import type { Lang } from '../../kit/board/copy';
import { Glance } from '../../kit/board/glance';
import { lanes, withOthers } from '../../kit/board/sessions';
import { AsksList, AsksPopover, AsksSheet } from '../../kit/board/stack';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { accessRequest } from '../vault/fixtures';

import { desktopInbox, DRAFT, DRAFT_P, phoneInbox } from './fixtures';

// One request under the first Bot and one from a Session of no Bot: what the summary and the first list show.
const few = (lang: Lang = 'zh') => withVault(lang, ['v-upload', 'v-cdn']);
// Every kind under the second Bot: a signature, a signing request whose summary withholds the key's name,
// and a secret to be given (it expires in days, not minutes).
const kinds = withVault();

const of = (bot: BotKey, lang: Lang = 'zh') => ({ bot, name: lanes(lang).find((lane) => lane.bot === bot)!.name });
const list = (all: Ask[], bot: BotKey, phone: boolean, lang: Lang = 'zh') => <AsksList asks={listed(all, bot)} of={of(bot, lang)} lang={lang} phone={phone} />;
const others = (all: Ask[], phone: boolean) => <AsksList asks={listed(all, null)} phone={phone} />;
const summary = (all: Ask[], phone: boolean, lang: Lang = 'zh') => <Glance lanes={withOthers(lang, all)} asks={all} lang={lang} phone={phone} />;

const desktop = (all: Ask[], over?: React.ReactNode, lang: Lang = 'zh') => desktopInbox(summary(all, false, lang), over);
const phone = (all: Ask[], over?: React.ReactNode, lang: Lang = 'zh') => phoneInbox(summary(all, true, lang), over);
const popover = (node: React.ReactNode) => <AsksPopover className="absolute right-46 top-88 z-40">{node}</AsksPopover>;

// The door: the request the row stands for, as the shipped dialog reads it.
const upload: VaultRequest = {
  ...accessRequest,
  id: 'vrq_store_upload',
  secret_name: 'STORE_UPLOAD_KEY',
  card: {
    ...(accessRequest.card as Record<string, unknown>),
    secret_name: 'STORE_UPLOAD_KEY',
    protection: 'protected',
    command: null,
    egress: 'upload.example.com',
    source_selector: { env: ['STORE_UPLOAD_KEY'] },
    grant_options: [{ grant_id: 'grt_store_upload', default_ttl_seconds: 300, session_binding_default: true, member_count: 1, member_snapshot: ['STORE_UPLOAD_KEY'] }],
  },
  session: { id: 'ses_store', title: '商店上架', label: null, platform: 'avibe', scope_kind: 'project', is_workbench: true },
};
const door = <VaultApprovalDialog request={upload} onResolved={() => {}} onClose={() => {}} />;

const designFrames: FrameSpec[] = frames([
  { ...DRAFT_P, height: 960, name: 'glance-phone', title: '保险库请求 · 摘要 · 手机：它是这位伙伴最急的一行（黄点）；不属于任何伙伴的会话提的，排在最后一条「其他会话」里', render: phone(few()) },
  { ...DRAFT, name: 'glance-desktop', title: '保险库请求 · 摘要 · 桌面', render: desktop(few()) },
  { ...DRAFT_P, name: 'list-phone', title: '保险库请求 · 清单 · 手机：排在「停着等」最前；写的是哪种请求、哪个密钥，谁提的、多久后过期；一个按钮，要 Passkey 的带指纹；没有 ×', render: phone(few(), <AsksSheet>{list(few(), 'pm', true)}</AsksSheet>) },
  { ...DRAFT, height: 1180, name: 'list-desktop', title: '保险库请求 · 清单 · 桌面：同一行；× 的位置空着，所以按钮和别的行对齐', render: desktop(few(), popover(list(few(), 'pm', false))) },
  { ...DRAFT, height: 1180, name: 'list-desktop-kinds', title: '保险库请求 · 清单 · 桌面 · 几种请求：签名、不带名字的签名摘要、要你填写的密钥（按天过期）', render: desktop(kinds, popover(list(kinds, 'cso', false))) },
  { ...DRAFT_P, height: 1100, name: 'list-phone-kinds', title: '保险库请求 · 清单 · 手机 · 几种请求', render: phone(kinds, <AsksSheet>{list(kinds, 'cso', true)}</AsksSheet>) },
  { ...DRAFT, name: 'list-desktop-others', title: '保险库请求 · 清单 · 桌面 · 「其他会话」那一条点开：不属于任何伙伴的会话找你的事', render: desktop(few(), <AsksPopover className="absolute right-46 top-136 z-40">{others(few(), false)}</AsksPopover>) },
  { ...DRAFT, name: 'open-desktop', title: '保险库请求 · 点「审阅」· 桌面：打开的是现在的审批对话框，没有新画的东西', render: desktop(few(), door) },
  { ...DRAFT_P, name: 'open-phone', title: '保险库请求 · 点「审阅」· 手机', render: phone(few(), door) },
  { ...DRAFT, height: 1200, name: 'board-desktop', title: '保险库请求 · 现场 · 桌面：提请求的那张卡写着「找你」，但不画成停着；最后一条泳道是「其他会话」，没有头像、没有那句话，卡上只有标题', render: () => <DesktopScreen page={<LivePage lanes={withOthers('zh', few())} />} /> },
  {
    ...DRAFT_P,
    height: 980,
    name: 'board-phone',
    title: '保险库请求 · 现场 · 手机：一列里最后一组是「其他会话」',
    render: () => (
      <div className="page-glow-console relative h-full overflow-hidden text-foreground">
        <BoardPhone lanes={withOthers('zh', few())} picked="go" />
      </div>
    ),
  },
  { ...DRAFT, height: 1180, name: 'list-desktop-en', title: '保险库请求 · 清单 · 桌面 · 英文（只为看版式）', render: desktop(few('en'), popover(list(few('en'), 'pm', false, 'en')), 'en') },
  { ...DRAFT_P, name: 'list-phone-en', title: '保险库请求 · 清单 · 手机 · 英文', render: phone(few('en'), <AsksSheet>{list(few('en'), 'pm', true, 'en')}</AsksSheet>, 'en') },
]);

export default designFrames;
