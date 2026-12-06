// A large attachment starts downloading from the shipped FileCard in a conversation. The proposed
// toast appears immediately, remains out of the composer's way, and reports only progress the save
// path actually knows: bytes + percentage with Content-Length, bytes alone without it, and a terminal
// success or failure only after the platform reports the save result.
import type { ReactNode } from 'react';

import { DownloadProgressToast, type DownloadToastState } from '../../kit/download-progress-toast';
import { frames } from '../../frame';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const filename = 'customer-interview-archive.zip';
const messages = [
  userSays('把访谈原片和转写稿打包给我，我要带到离线评审里。', 18),
  agentSays(
    `整理好了。压缩包比较大，点下载后可以继续留在这个会话里：\n\n[${filename}](/api/media/tok_interviews)`,
    12,
  ),
];

const api = {
  '/api/media/tok_interviews/meta': {
    name: filename,
    ext: 'zip',
    size: 1_835_008_000,
    content_type: 'application/zip',
  },
};

const fixtures = chatFixtures({
  session: { title: '离线评审材料' },
  messages,
  api,
});

function withToast(page: ReactNode, state: DownloadToastState) {
  return () => (
    <div className="relative h-full">
      {page}
      <div className="pointer-events-none fixed right-3 bottom-32 left-3 z-[100] md:right-4 md:bottom-24 md:left-auto md:w-96">
        <DownloadProgressToast filename={filename} state={state} />
      </div>
    </div>
  );
}

const desktop = chatDesktop();
const phone = chatPhone();

const states: { name: string; title: string; state: DownloadToastState }[] = [
  {
    name: 'known',
    title: '下载 Toast · 已知总量：已下 / 总量与百分比',
    state: { kind: 'known', downloaded: '700 MB', total: '1.7 GB', percent: 40 },
  },
  {
    name: 'unknown',
    title: '下载 Toast · 未知总量：只报真实已下载字节',
    state: { kind: 'unknown', downloaded: '700 MB' },
  },
  {
    name: 'saved',
    title: '下载 Toast · 保存成功后才报完成',
    state: { kind: 'saved' },
  },
  {
    name: 'failed',
    title: '下载 Toast · 保存失败，可重试',
    state: { kind: 'failed', reason: '连接中断，文件没有完整保存。' },
  },
];

export default frames([
  ...states.map(({ name, title, state }) => ({
    name,
    title,
    width: 1192,
    height: 900,
    status: 'proposed' as const,
    route: chatRoute(),
    fixtures,
    render: withToast(desktop, state),
  })),
  ...states.map(({ name, title, state }) => ({
    name: `phone-${name}`,
    title: `${title} · iPhone 窄屏`,
    width: 390,
    height: 844,
    status: 'proposed' as const,
    route: chatRoute(),
    fixtures,
    render: withToast(phone, state),
  })),
]);
