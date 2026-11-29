// App Store 1.0 screenshots (owner, 2026-11-30): the iOS App's own screens, as the shipped
// components draw them with clean fixture data, at the 6.9-inch size. Shot with
// `npm run design:shot -- appstore --scale 3`, so each is 1320×2868; the captions are added
// above each shot outside the frame. Each reuses a shipped frame and only resizes it.
import { frames, type FrameSpec } from '../../frame';
import { IPHONE_17_PRO_MAX } from '../../shell/fixtures';
import holdMobile from '../composer/hold-mobile.design';
import healthLanding from '../health/landing.design';
import inboxPage from '../inbox/inbox-page.design';
import switcher from '../mobile-app/switcher.design';
import botConversation from '../mobile/bot-conversation.design';
import showPages from '../show-pages/show-pages.design';

const shot = (from: FrameSpec[], source: string, name: string, title: string): FrameSpec => {
  const spec = from.find((frame) => frame.name === source);
  if (!spec) throw new Error(`appstore/screenshots: no frame "${source}"`);
  return { ...spec, ...IPHONE_17_PRO_MAX, name, title, status: 'shipped' };
};

const designFrames = frames([
  shot(botConversation, 'main-running', '1-conversation', 'App Store 1 · A conversation with your AI partner'),
  shot(holdMobile, 'd-recording', '2-hold-to-talk', 'App Store 2 · Hold to talk'),
  shot(inboxPage, 'phone', '3-inbox', 'App Store 3 · Inbox'),
  shot(showPages, 'phone', '4-show-pages', 'App Store 4 · Show Pages'),
  shot(switcher, 'sheet-default-en', '5-instances-en', 'App Store 5 · Instances · English'),
  shot(switcher, 'sheet-default-zh', '5-instances-zh', 'App Store 5 · Instances · 中文'),
  shot(healthLanding, 'phone', '6-health', 'App Store 6 · Connect Apple Health'),
]);

export default designFrames;
