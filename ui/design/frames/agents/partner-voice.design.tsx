// The voice a partner speaks with: the sheet behind the row 「声音」 of 「它的设置」 (the row itself is in
// agents/partner-settings-rows). Drawn with the shipped `VoiceSheet`, one frame a state.
import type { VoiceSheetProps } from '@/components/workbench/bots/VoiceSheet';

import { frames, type FrameSpec } from '../../frame';
import { PartnerVoiceScene } from './PartnerVoiceScene';

const PHONE = { width: 390, height: 844 };
const sheet = (name: string, title: string, props: Partial<VoiceSheetProps> = {}, size = PHONE): FrameSpec => ({
  name, title, ...size, status: 'shipped', route: '/agents', render: () => <PartnerVoiceScene {...props} />,
});

const designFrames = frames([
  sheet('sheet', '伙伴的声音 · 四个声音，没选过的时候是默认那个'),
  sheet('speaking', '伙伴的声音 · 点一个：它念一句，同时选上', { chosen: 'longanhuan_v3.1', playing: 'longanhuan_v3.1' }),
  sheet('failed', '伙伴的声音 · 这一句放不出来：选上了，那一行自己说', { chosen: 'xunanchuan_v3.1', failed: 'xunanchuan_v3.1' }),
  sheet('unsaved', '伙伴的声音 · 没有存上：对勾回到原来那个，那一行自己说', { playing: 'longanfengyue_v3.1', unsaved: 'longanfengyue_v3.1' }),
  sheet('no-hardware', '伙伴的声音 · 还没接语音硬件：最下面那行说，照样能选', { hardware: false }),
  sheet('desktop', '伙伴的声音 · 电脑上', { chosen: 'longanfengyue_v3.1', playing: 'longanfengyue_v3.1' }, { width: 1280, height: 800 }),
]);

export default designFrames;
