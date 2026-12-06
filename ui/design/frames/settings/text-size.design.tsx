// Settings · General · Appearance: 界面字号 and 内容字号, under the theme cards.
//
// The card is drawn at rest and after an edit, on a desktop and a phone, and then the interface
// scale is drawn by applying it: the last two frames are this same settings page rendering at the
// two ends of its own range, so "极值下不挤坏" is something to look at rather than a claim.
import { frames } from '../../frame';
import { CONTENT_FONT_DEFAULT, InterfaceScale, UI_FONT_MAX, UI_FONT_MIN } from '../../kit/text-size';
import { GeneralWithTextSize } from './text-size.preview';
import { settingsFixtures, settingsPage } from './fixtures';

const route = '/settings/general';
const fixtures = settingsFixtures();

const page = settingsPage('general', <GeneralWithTextSize />);
const edited = settingsPage('general', <GeneralWithTextSize values={{ ui: 16, content: 18 }} />);
const phone = settingsPage('general', <GeneralWithTextSize focus="card" />);
/** The page rendering at a value of 界面字号, with that value in its own field. */
const scaled = (px: number) => {
  const atSize = settingsPage('general', (
    <GeneralWithTextSize focus="appearance" values={{ ui: px, content: CONTENT_FONT_DEFAULT }} />
  ));
  return () => <InterfaceScale px={px}>{atSize()}</InterfaceScale>;
};

const DESKTOP = { width: 1440, height: 900 };
const PHONE = { width: 390, height: 844 };

const designFrames = frames([
  {
    name: 'default',
    title: '设置 · 外观 · 字号（默认）',
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures,
    render: page,
  },
  {
    name: 'changed',
    title: '设置 · 外观 · 字号（改过，可恢复默认）',
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures,
    render: edited,
  },
  {
    name: 'phone',
    title: '设置 · 外观 · 字号 · 手机',
    ...PHONE,
    status: 'proposed',
    route,
    fixtures,
    render: phone,
  },
  {
    name: 'interface-max',
    title: `设置 · 界面字号 ${UI_FONT_MAX}（上限）`,
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures,
    render: scaled(UI_FONT_MAX),
  },
  {
    name: 'interface-min',
    title: `设置 · 界面字号 ${UI_FONT_MIN}（下限）`,
    ...DESKTOP,
    status: 'proposed',
    route,
    fixtures,
    render: scaled(UI_FONT_MIN),
  },
]);

export default designFrames;
