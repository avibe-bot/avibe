// A large attachment starts downloading from the shipped FileCard in a conversation. The
// toast appears immediately, remains out of the composer's way, and reports only progress the save
// path actually knows: bytes + percentage with Content-Length, bytes alone without it, and a terminal
// success or failure only after the platform reports the save result.
import type { ReactNode } from 'react';

import { DownloadProgressToast, DownloadToastStack } from '@/components/ui/download-progress-toast';
import type { DownloadState } from '@/lib/attachmentDownload';
import { frames } from '../../frame';
import { DownloadCompletionWithActions } from '../../kit/download-completion-actions';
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

function withToast(page: ReactNode, toast: ReactNode) {
  return () => (
    <div className="relative h-full">
      {page}
      <div className="pointer-events-none fixed inset-x-0 bottom-32 z-[100] md:bottom-28">
        <DownloadToastStack>{toast}</DownloadToastStack>
      </div>
    </div>
  );
}

const desktop = chatDesktop();
const phone = chatPhone();

const received = 700 * 1024 * 1024;
const states: { name: string; title: string; state: DownloadState }[] = [
  {
    name: 'known',
    title: '下载 Toast · 已知总量：已下 / 总量与百分比',
    state: { kind: 'downloading', received, total: api['/api/media/tok_interviews/meta'].size },
  },
  {
    name: 'unknown',
    title: '下载 Toast · 未知总量：只报真实已下载字节',
    state: { kind: 'downloading', received },
  },
  {
    name: 'saved',
    title: '下载 Toast · 保存成功后才报完成',
    state: { kind: 'saved', inDownloads: true },
  },
  {
    name: 'failed',
    title: '下载 Toast · 保存失败，可重试',
    state: { kind: 'failed', reason: 'connection' },
  },
];

const designFrames = frames([
  ...states.map(({ name, title, state }) => ({
    name,
    title,
    width: 1192,
    height: 900,
    status: name === 'saved' ? 'proposed' as const : 'shipped' as const,
    route: chatRoute(),
    fixtures,
    render: withToast(desktop, name === 'saved'
      ? <DownloadCompletionWithActions filename={filename} />
      : <DownloadProgressToast filename={filename} state={state} />),
  })),
  ...states.map(({ name, title, state }) => ({
    name: `phone-${name}`,
    title: `${title} · iPhone 窄屏`,
    width: 390,
    height: 844,
    status: 'shipped' as const,
    route: chatRoute(),
    fixtures,
    render: withToast(phone, <DownloadProgressToast filename={filename} state={state} />),
  })),
]);

export default designFrames;
