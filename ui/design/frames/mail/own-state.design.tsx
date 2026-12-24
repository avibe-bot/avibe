// When this Avibe itself cannot exchange letters with other Avibes (proposal). One quiet line under the
// switch that turns mail on, with the one thing to do: nothing in a chat, no notice, and gone when it is
// solved. The switch is not in the interface yet, so the frame draws it too: one more row of the shipped
// Settings › Experimental page (kit/mail-own-state); every other row is the page's own.
//   working        mail is on and nothing stands in the way: no line
//   unpaired       this Avibe was never paired
//   repair         avibe.bot says this computer is not the one paired last: pair again
//   locked         macOS has not let Avibe use the mail key (nobody answered, or the keychain is locked).
//                  At the Mac the button asks the system again; away from it the system's window still
//                  opens on the Mac, so the button says so, and once pressed the line says where to look
//   lost           the key is gone or belongs to an older state: a new key, which cannot be undone
//   lost-confirm   so it asks once before it does it
//   stale          the key is here, but sealed letters from before a new pairing still lie here: the same
//                  button, and its own question, because other letters are lost
//   failed         he confirmed and it could not be done: nothing changed, the line stays, and the page says
//                  so where it says that a switch could not be saved
//   not-offered    avibe.bot does not offer letters to this Avibe yet: nothing he can do, so no button
//   unreadable     the key is there but could not be read for more than ten minutes: Avibe keeps trying
//   unknown        the setting itself could not be read: no switch (it would claim "off") and no line; the
//                  page says so where it says that a switch could not be saved
// At most one line shows, the first cause that applies, in this order: unpaired, repair, not-offered,
// locked, unreadable, lost, stale.
// The same frames read in English with `--lang en`.
import type { ReactNode } from 'react';
import { Route, Routes } from 'react-router-dom';

import { SettingsLayout } from '@/components/settings/SettingsLayout';
import { SettingsExperimentalPage } from '@/components/settings/experimental/SettingsExperimentalPages';
import { EXPERIMENTAL_PATH } from '@/components/settings/experimental/SettingsVoiceboxPage';
import { SOURCE_FILTER_HOOKS } from '@/components/settings/experimental/sourceFilterApi';

import { frames, type FrameSpec } from '../../frame';
import { type MailBlock, MailExperimentRow, type MailNewKeyConfirm, MailRowAlert } from '../../kit/mail-own-state';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { type Patch, PatchedScreen } from '../../shell/PatchedScreen';
import { settingsFixtures } from '../settings/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = <T,>(zh: T, en: T): T => (isEn ? en : zh);

// ----- The words (Product's, the Mailbox lead's and the designer's, as Product accepted them) -----

const row = {
  title: pick('伙伴之间写信', 'Letters between Bots'),
  description: pick(
    '你的伙伴可以互相写信，也可以和别的 Avibe 上的伙伴通信。寄给别的 Avibe 的信，只有对方能打开。',
    'Your Bots can write to each other and to Bots on other Avibes. A letter to another Avibe can be opened only there.',
  ),
};
const unpaired: MailBlock = {
  line: pick('和别的 Avibe 通信要先配对。', 'Pair this Avibe to exchange letters with other Avibes.'),
  action: pick('配对', 'Pair'),
};
const notOffered: MailBlock = {
  line: pick('这台 Avibe 暂时还不能和别的 Avibe 通信。', "This Avibe can't exchange letters with other Avibes yet."),
};
const unreadable: MailBlock = {
  line: pick('邮件钥匙暂时读不出来，Avibe 会继续尝试，信先等着。', "The mail key can't be read right now. Avibe keeps trying. Letters are waiting."),
};
const repair: MailBlock = {
  line: pick('这台 Avibe 要重新配对，才能和别的 Avibe 通信。', 'Pair this Avibe again to exchange letters with other Avibes.'),
  action: pick('重新配对', 'Pair again'),
};
const lockedLine = pick('系统还没有允许使用邮件钥匙，信先等着。', "The system hasn't allowed the mail key yet. Letters are waiting.");
const locked: MailBlock = { line: lockedLine, action: pick('允许', 'Allow') };
// "At the Mac" is a page loaded from this very computer (the desktop app or a browser there). Anywhere
// else the button says where the system's window will open.
const lockedAway: MailBlock = { line: lockedLine, action: pick('在 Mac 上允许', 'Allow on the Mac') };
// Once pressed, the line says where to look.
const lockedAsked: MailBlock = {
  line: pick('允许的窗口已经在 Mac 上打开，去那里点一下。信先等着。', "The system's window is open on the Mac. Allow it there. Letters are waiting."),
  action: lockedAway.action,
};
const lost: MailBlock = {
  line: pick(
    '这台 Avibe 的邮件钥匙不在了。有旧电脑的备份就先恢复；换新钥匙的话，还在等你的信会丢失，和你通信的人会被问到还是不是你。',
    "This Avibe's mail key is gone. If you have a backup of the old computer, restore it first. With a new key, letters still waiting for you are lost, and the people you write with will be asked whether it's still you.",
  ),
  action: pick('换新钥匙', 'Make a new key'),
};
const stale: MailBlock = {
  line: pick('这里还有重新配对之前留下的信。换新钥匙会删除它们。', 'Letters from before this Avibe was paired again are still here. A new key deletes them.'),
  action: lost.action,
};
const failed = pick('没有换成，什么都没变。请稍后再试。', 'Nothing was changed. Try again later.');
const notRead = pick('没能读取写信设置。', "Couldn't load the mail setting.");
const confirmNewKey: MailNewKeyConfirm = {
  title: pick('换新的邮件钥匙？', 'Make a new mail key?'),
  description: pick(
    '不能撤销。还在等你的信会丢失，和你通信的人会被问到还是不是你。',
    "This can't be undone. Letters still waiting for you are lost, and the people you write with will be asked whether it's still you.",
  ),
  confirm: pick('换新钥匙', 'Make a new key'),
  cancel: pick('取消', 'Cancel'),
};

const confirmStale: MailNewKeyConfirm = {
  ...confirmNewKey,
  description: pick(
    '不能撤销。重新配对之前留下的信会被删除，和你通信的人会被问到还是不是你。',
    "This can't be undone. Letters from before the new pairing are deleted, and the people you write with will be asked whether it's still you.",
  ),
};

// ----- The shipped page, with the proposed row as its last -----

const fixtures = settingsFixtures({
  '/api/settings/experimental/source-filter': {
    ok: true,
    enabled: false,
    scope: 'selected',
    dir: '/Users/demo/.avibe/hooks/source_filter',
    hooks: Object.fromEntries(SOURCE_FILTER_HOOKS.map((name) => [name, { found: false, last_failure: null }])),
    session_ids: [],
    selected_sessions: [],
    selected_count: 0,
    eligible_count: 0,
  },
  '/api/settings/experimental/voicebox': {
    ok: true,
    enabled: false,
    model: 'm5stack-cores3',
    models: [{ id: 'm5stack-cores3', name: 'M5Stack CoreS3' }],
    host_name: 'Studio Mac',
    bots: [{ id: 'main', name: 'Vibey' }],
    plugin: { state: 'missing', source: 'shipped', version: null, download_size: null },
    installed: false,
    reason: null,
  },
});

const page = (
  <Routes>
    <Route path="/settings" element={<SettingsLayout />}>
      <Route path={EXPERIMENTAL_PATH} element={<SettingsExperimentalPage />} />
    </Route>
  </Routes>
);
// The list of experiments: the information cocoon's row is always in it.
const list = (root: HTMLElement) => root.querySelector('[data-experiment="source-filter"]')?.parentElement ?? null;
const lastRow = (node: ReactNode, alert?: string): Patch[] => [
  { key: 'mail', find: list, place: 'append', node },
  ...(alert ? [{ key: 'failed', find: list, place: 'after' as const, node: <MailRowAlert>{alert}</MailRowAlert> }] : []),
];
const withRow = (block?: MailBlock, confirm?: MailNewKeyConfirm, alert?: string) => () => (
  <PatchedScreen patches={lastRow(<MailExperimentRow {...row} enabled block={block} confirm={confirm} />, alert)}>{page}</PatchedScreen>
);
// The setting could not be read: the row without its switch, and the page's sentence under the list.
const unknown = () => <PatchedScreen patches={lastRow(<MailExperimentRow {...row} />, notRead)}>{page}</PatchedScreen>;

const DESKTOP = { width: 1440, height: 800 };
// Taller than a phone: a frame cannot scroll, and the row is the page's last.
const PHONE = { width: IPHONE_17_PRO.width, height: 1060 };
const frame = (name: string, title: string, size: { width: number; height: number }, block?: MailBlock, confirm?: MailNewKeyConfirm, alert?: string): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'proposed',
  route: EXPERIMENTAL_PATH,
  fixtures,
  render: withRow(block, confirm, alert),
});

const designFrames = frames([
  frame('working-desktop', '写信开着，一切正常：没有这一行 · 桌面', DESKTOP),
  frame('unpaired-desktop', '还没配对过 · 桌面', DESKTOP, unpaired),
  frame('unpaired-phone', '还没配对过 · 手机', PHONE, unpaired),
  frame('repair-desktop', '要重新配对 · 桌面', DESKTOP, repair),
  frame('repair-phone', '要重新配对 · 手机', PHONE, repair),
  frame('not-offered-desktop', '暂时还没开放给这台 Avibe · 桌面', DESKTOP, notOffered),
  frame('not-offered-phone', '暂时还没开放给这台 Avibe · 手机', PHONE, notOffered),
  frame('locked-desktop', '系统还没有允许用钥匙 · 就在这台 Mac 上', DESKTOP, locked),
  frame('locked-phone', '系统还没有允许用钥匙 · 不在 Mac 旁边（手机）', PHONE, lockedAway),
  frame('locked-asked-phone', '系统还没有允许用钥匙 · 点过之后（手机）', PHONE, lockedAsked),
  frame('unreadable-desktop', '钥匙暂时读不出来 · 桌面', DESKTOP, unreadable),
  frame('unreadable-phone', '钥匙暂时读不出来 · 手机', PHONE, unreadable),
  frame('lost-desktop', '钥匙不在了 · 桌面', DESKTOP, lost),
  frame('lost-phone', '钥匙不在了 · 手机', PHONE, lost),
  frame('lost-confirm-desktop', '换新钥匙之前问一次 · 桌面', DESKTOP, lost, confirmNewKey),
  frame('lost-confirm-phone', '换新钥匙之前问一次 · 手机', IPHONE_17_PRO, lost, confirmNewKey),
  frame('stale-desktop', '还有重新配对之前留下的信 · 桌面', DESKTOP, stale),
  frame('stale-phone', '还有重新配对之前留下的信 · 手机', PHONE, stale),
  frame('stale-confirm-desktop', '重新配对之前的信：换新钥匙之前问一次 · 桌面', DESKTOP, stale, confirmStale),
  frame('stale-confirm-phone', '重新配对之前的信：换新钥匙之前问一次 · 手机', IPHONE_17_PRO, stale, confirmStale),
  frame('failed-desktop', '确认了，但没有换成 · 桌面', DESKTOP, lost, undefined, failed),
  frame('failed-phone', '确认了，但没有换成 · 手机', PHONE, lost, undefined, failed),
  { ...frame('unknown-desktop', '写信设置读不出来：没有开关 · 桌面', DESKTOP), render: unknown },
  { ...frame('unknown-phone', '写信设置读不出来：没有开关 · 手机', PHONE), render: unknown },
]);

export default designFrames;
