// The voices a partner can speak with, in the order its settings show them. The server holds which one is in
// force (`core/bot_voices.py`, the same list: `tests/test_bots.py` compares the two); names and words are in
// `bots.voice.*`. Each one's sample is carried in the App, one a language, so listening costs nothing and works
// offline.
import fengyueEn from '@/assets/voices/longanfengyue.en.mp3';
import fengyueZh from '@/assets/voices/longanfengyue.zh.mp3';
import huanEn from '@/assets/voices/longanhuan.en.mp3';
import huanZh from '@/assets/voices/longanhuan.zh.mp3';
import lingxinEn from '@/assets/voices/longanlingxin.en.mp3';
import lingxinZh from '@/assets/voices/longanlingxin.zh.mp3';
import nanchuanEn from '@/assets/voices/xunanchuan.en.mp3';
import nanchuanZh from '@/assets/voices/xunanchuan.zh.mp3';

export const DEFAULT_BOT_VOICE = 'longanlingxin_v3.1';

export const BOT_VOICES = [
  { id: 'longanhuan_v3.1', key: 'huan', sample: { zh: huanZh, en: huanEn } },
  { id: 'longanlingxin_v3.1', key: 'lingxin', sample: { zh: lingxinZh, en: lingxinEn } },
  { id: 'longanfengyue_v3.1', key: 'fengyue', sample: { zh: fengyueZh, en: fengyueEn } },
  { id: 'xunanchuan_v3.1', key: 'nanchuan', sample: { zh: nanchuanZh, en: nanchuanEn } },
] as const;
