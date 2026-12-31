// The page the link in the mail about a new device opens. Every name and address is made up; 203.0.113.0/24 is a
// range kept for examples.
import { StrikePage, type NewDevice, type StrikeState } from '@/components/devices/NewDevice';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';

const device: NewDevice = {
  name: 'Safari · iPhone', kind: 'browser', account: 'max@example.test',
  record: { at: new Date(DESIGN_NOW).toISOString(), country: 'CN', ip: '203.0.113.24', seen: 'tunnel' },
};
const page = (name: string, title: string, state: StrikeState, size = { width: 390, height: 844 }): FrameSpec => ({
  name, title, ...size, status: 'shipped',
  render: () => <StrikePage device={device} host="max-app.avibe.bot" state={state} />,
});

const designFrames = frames([
  page('link-phone', '手机 · 邮件里的按钮打开的一页：打开它什么都不会发生', 'ask'),
  page('link-done-phone', '手机 · 点了「让它退出」', 'done'),
  page('link-used-phone', '手机 · 这个链接用过了', 'used'),
  page('link-expired-phone', '手机 · 过了 7 天', 'expired'),
  page('link-gone-phone', '手机 · 这台设备已经不在了', 'gone'),
  page('link-desktop', '桌面 · 同一页', 'ask', { width: 1280, height: 800 }),
]);

export default designFrames;
