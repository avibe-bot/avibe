export const DEVICE_STORAGE_WAITING_KEY = 'device.storageWaiting';
export const SERVICE_RUNTIME_ANCHOR = 'service-runtime';
export const SERVICE_RUNTIME_RESTART_PATH = `/settings/service#${SERVICE_RUNTIME_ANCHOR}`;

const RESTART_LINK_RE = /^([\s\S]*?)<restart>([\s\S]+?)<\/restart>([\s\S]*)$/;

export function parseRestartLinkTemplate(
  template: string,
): { before: string; label: string; after: string } | null {
  const match = RESTART_LINK_RE.exec(template);
  if (!match) return null;
  const [, before, label, after] = match;
  // Reject stray or nested tags so a malformed translation never leaks raw markup.
  if (before.includes('<') || label.includes('<') || after.includes('<')) return null;
  return { before, label, after };
}
