// Hold-to-talk frosted-glass overlay frames over a dense real conversation (phone 390×844,
// light & dark): resting hold, target under finger (Lock active, Cancel/Edit scaled 0.94),
// locked (Send in Lock slot), and Cancel armed.
//
// Approved live on the owner's iPhone via the session Show Page
// (https://alex-app.avibe.bot/show/seshvzarfatc5/, commit eff1bb500cf7).
// Note: headless Chromium `design:shot` captures verify layout and Chromium compositing only;
// they do not render iOS / Apple WebKit CABackdropLayer compositing — inspect real WebKit
// translucency and progressive halo fade on the live Show Page in Safari / iOS App.
import type { ReactNode } from 'react';

import type { ComposerHoldView } from '@/components/voice/ComposerHold';

import { frames } from '../../frame';
import { HeldComposer, type HeldTarget } from '../../shell/HeldComposer';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { csoDenseMessages, csoFixtures, said } from './fixtures';

const cso: HeldTarget = { bot: 'cso' };
const denseFixtures = () => csoFixtures({ messages: csoDenseMessages });
const recording = { phase: 'recording', text: said.text, stash: said.stash, seconds: 6 } as const;

const overDense = (state: Partial<ComposerHoldView>) => (): ReactNode => (
  <PhoneConversation
    overlay={<HeldComposer pointer="touch" to={cso} hold={state} />}
  />
);

const designFrames = frames([
  {
    name: 'holding-resting',
    title: '按住说话毛玻璃 · 静息按住（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'approved',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, over: 'home' }),
  },
  {
    name: 'holding-target',
    title: '按住说话毛玻璃 · 手指移到锁定（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'approved',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, over: 'lock' }),
  },
  {
    name: 'locked',
    title: '按住说话毛玻璃 · 已锁定（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'approved',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, phase: 'locked', seconds: 8 }),
  },
  {
    name: 'cancel',
    title: '按住说话毛玻璃 · 滑到取消（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'approved',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, phase: 'armed', over: 'cancel', seconds: 7 }),
  },
]);

export default designFrames;
