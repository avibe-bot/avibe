import { useEffect, useState } from 'react';

import { useApi } from '../../context/ApiContext';

/** The instance setting ``ui.steer_session_messages`` (Settings › Messages): a message the reader
 *  sends to an ordinary Session reaches it at once, as it does in a Bot's conversation, instead of
 *  waiting in the Session's queue. Off unless the config says so. */
const steersSessionMessages = (config: unknown): boolean => {
  const ui = (config as { ui?: { steer_session_messages?: unknown } } | null | undefined)?.ui;
  return ui?.steer_session_messages === true;
};

/** The setting as the chat bootstrap read it, following a later save made in this tab (the config the
 *  Settings page saved), so the composer's words change when the switch does. */
export function useSteerSessionMessages(bootstrapConfig: unknown): boolean {
  const api = useApi();
  const [live, setLive] = useState<{ base: unknown; value: boolean } | null>(null);
  useEffect(() => {
    if (typeof api?.onConfigChanged !== 'function') return undefined;
    return api.onConfigChanged((next) => {
      // A config answer with no ``ui`` section says nothing about the setting.
      if (next && typeof next === 'object' && 'ui' in next) {
        setLive({ base: bootstrapConfig, value: steersSessionMessages(next) });
      }
    });
  }, [api, bootstrapConfig]);
  return live && live.base === bootstrapConfig ? live.value : steersSessionMessages(bootstrapConfig);
}
