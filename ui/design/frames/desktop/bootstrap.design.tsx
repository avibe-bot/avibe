// Desktop App bootstrap window (`desktop/index.html`, `desktop/src/main.ts`, `desktop/src/styles.css`).
// Starting/probing states hide the local loopback address; failure states that carry a validated
// loopback origin keep it below the message for diagnosis (and to anchor copy such as
// `runtime_ownership_lost`).
import { BootstrapCardView } from '@/desktop/BootstrapCardView';
import type { BootstrapStatus } from '@/desktop/bootstrapView';

import { frames, type FrameSpec } from '../../frame';

const LOOPBACK_ORIGIN = 'http://127.0.0.1:5123';

const frame = (
  name: string,
  title: string,
  status: BootstrapStatus | null,
  slow = false,
): FrameSpec => ({
  name,
  title,
  width: 880,
  height: 600,
  status: 'shipped',
  render: () => <BootstrapCardView status={status} slow={slow} />,
});

const designFrames = frames([
  frame('starting', '启动卡片 · 正在启动（不显示本地地址）', {
    phase: 'starting',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'starting' },
    retryable: false,
  }),
  frame(
    'starting-slow',
    '启动卡片 · 启动超过 15 秒（提示行出现，仍不显示本地地址）',
    {
      phase: 'starting',
      origin: LOOPBACK_ORIGIN,
      attempt: 8,
      notice: { code: 'starting' },
      retryable: false,
    },
    true,
  ),
  frame('failed-timeout', '失败卡片 · 启动超时（保留已校验的本地地址用于排查）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 60,
    notice: { code: 'ready_timeout', seconds: 120 },
    retryable: true,
  }),
  frame('failed-ownership-lost', '失败卡片 · 此地址上的运行时已更换（保留本地地址与文案对应）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'runtime_ownership_lost' },
    retryable: true,
  }),
  frame('failed-not-found', '失败卡片 · 未安装 Runtime（无地址时不留空行，显示重试与安装帮助）', {
    phase: 'failed',
    origin: '',
    attempt: 0,
    notice: { code: 'runtime_not_found' },
    retryable: true,
  }),
]);

export default designFrames;
