// WebKit-verified hold-to-talk frosted glass frames over a dense real conversation
// (phone 390×844, light & dark): BEFORE (rc10 Chromium vs WebKit side-by-side) and
// AFTER (holding, locked, cancel armed) rendered in real WebKit.
import type { ReactNode } from 'react';

import type { ComposerHoldView } from '@/components/voice/ComposerHold';

import { frames } from '../../frame';
import { Rc10VoiceGlassBefore } from '../../kit/voice-glass-before';
import { HeldComposer, type HeldTarget } from '../../shell/HeldComposer';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { csoDenseMessages, csoFixtures, said } from './fixtures';

const cso: HeldTarget = { bot: 'cso' };
const denseFixtures = () => csoFixtures({ messages: csoDenseMessages });
const recording = { phase: 'recording', text: said.text, stash: said.stash, seconds: 6 } as const;

const overDense = (state: Partial<ComposerHoldView>, before = false) => (): ReactNode => {
  const view = (
    <PhoneConversation
      overlay={<HeldComposer pointer="touch" to={cso} hold={state} />}
    />
  );
  return before ? <Rc10VoiceGlassBefore>{view}</Rc10VoiceGlassBefore> : view;
};

const designFrames = frames([
  {
    name: 'before-rc10-chromium',
    title: 'BEFORE (rc10) · Chromium · 已锁定（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'proposed',
    engine: 'chromium',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, phase: 'locked', seconds: 8 }, true),
  },
  {
    name: 'before-rc10-webkit',
    title: 'BEFORE (rc10) · WebKit · 已锁定（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'proposed',
    engine: 'webkit',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, phase: 'locked', seconds: 8 }, true),
  },
  {
    name: 'after-holding-webkit',
    title: 'AFTER · WebKit · 按住录音中（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'proposed',
    engine: 'webkit',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense(recording),
  },
  {
    name: 'after-locked-webkit',
    title: 'AFTER · WebKit · 已锁定（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'proposed',
    engine: 'webkit',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, phase: 'locked', seconds: 8 }),
  },
  {
    name: 'after-cancel-webkit',
    title: 'AFTER · WebKit · 滑到取消（密集对话文字上方）',
    width: 390,
    height: 844,
    status: 'proposed',
    engine: 'webkit',
    route: '/chat/ses_cso',
    fixtures: denseFixtures(),
    render: overDense({ ...recording, phase: 'armed', over: 'cancel', seconds: 7 }),
  },
]);

export default designFrames;
