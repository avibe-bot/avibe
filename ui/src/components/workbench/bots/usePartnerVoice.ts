// The voice a partner speaks with, for its settings: the row's words, and the sheet that plays and picks.
// ui/design: agents/partner-voice/*
import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { voiceboxApi } from '@/components/settings/experimental/voiceboxApi';
import { useApi } from '@/context/ApiContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { appLanguageFor } from '@/i18n/options';
import { nextBotActivityReadOrder, type Bot } from '@/lib/bots';
import { BOT_VOICES, DEFAULT_BOT_VOICE } from '@/lib/botVoices';

import type { VoiceSheetProps } from './VoiceSheet';
import { useVoicePlayer } from './useVoicePlayer';

export interface PartnerVoiceEntry {
  /** The name of the voice in force: the default's until another was chosen. */
  name: string;
  /** Opens the sheet; absent for a reader who may not change the partner. */
  onOpen?: () => void;
}

/** Chooses for one partner. The mark moves at the tap and goes back if the server did not keep it. Listening
 *  through the list is one choice after another, so they are saved in turn, and only the last one waiting. */
function useVoiceChoice(bot: Bot | undefined) {
  const api = useApi();
  const { rosterReadOrder = 0, refresh, afterWrite } = useBots();
  const [wish, setWish] = useState<string | null>(null);
  const [saved, setSaved] = useState<{ voice: string; order: number } | null>(null);
  const [unsaved, setUnsaved] = useState<string | null>(null);
  const waiting = useRef<string | null>(null);
  const saving = useRef(false);
  const handle = bot?.handle;

  const choose = async (voice: string) => {
    if (!handle) return;
    setUnsaved(null);
    setWish(voice);
    waiting.current = voice;
    if (saving.current) return;
    saving.current = true;
    while (waiting.current !== null) {
      const next = waiting.current;
      waiting.current = null;
      const kept = await api.updateBot(handle, { voice: next }).then(
        // A list read before this answer may still name the voice from before it.
        () => { setSaved({ voice: next, order: nextBotActivityReadOrder() }); return true; },
        () => false,
      );
      if (waiting.current !== null) continue;
      setWish(null);
      if (!kept) setUnsaved(next);
    }
    saving.current = false;
    // Another device may have chosen while this answer was on its way, and the read its event asked for may be
    // over by now: one read after the answer settles which voice is in force.
    void (refresh ?? afterWrite)();
  };

  const known = saved && saved.order > rosterReadOrder ? saved.voice : bot?.voice;
  return { chosen: wish ?? known, unsaved, choose, forget: useCallback(() => setUnsaved(null), []) };
}

/** Whether voice hardware is connected to this Avibe: `undefined` until read, `null` where it is not known.
 *  Its settings are the Owner's alone, so nobody else asks. */
function useVoiceHardware(open: boolean) {
  const owner = useInstanceAuthorization().capabilities.is_instance_owner;
  const [connected, setConnected] = useState<boolean | null | undefined>(undefined);
  const asked = open && owner;
  useEffect(() => {
    if (!asked) return;
    let live = true;
    voiceboxApi.get().then(
      (status) => { if (live) setConnected(status.installed && status.paired && status.binding?.confirmed === true); },
      () => { if (live) setConnected(null); },
    );
    return () => { live = false; };
  }, [asked]);
  return owner ? connected : null;
}

export function usePartnerVoice(bot: Bot | undefined, canEdit: boolean): { entry: PartnerVoiceEntry | null; sheet: VoiceSheetProps | null } {
  const { t, i18n } = useTranslation();
  const bots = useBots();
  const [open, setOpen] = useState(false);
  const player = useVoicePlayer();
  const { chosen, unsaved, choose, forget } = useVoiceChoice(bot);
  const hardware = useVoiceHardware(open);

  // An Avibe from before the voices names none, and could not keep a choice.
  if (!bot || !chosen) return { entry: null, sheet: null };
  const language = appLanguageFor(i18n.resolvedLanguage ?? i18n.language);
  const inForce = BOT_VOICES.find((voice) => voice.id === chosen);
  return {
    entry: { name: inForce ? t(`bots.voice.names.${inForce.key}`) : chosen, onOpen: canEdit ? () => { forget(); setOpen(true); } : undefined },
    sheet: canEdit ? {
      open,
      onOpenChange: (next) => {
        setOpen(next);
        if (next) return;
        player.stop();
        forget();
      },
      partner: bots.displayName(bot),
      voices: BOT_VOICES.map(({ id, key }) => ({
        id,
        name: t(`bots.voice.names.${key}`),
        words: t(`bots.voice.words.${key}`),
        isDefault: id === DEFAULT_BOT_VOICE,
      })),
      chosen,
      playing: player.playing,
      failed: player.failed,
      unsaved,
      hardware,
      onTap: (id) => {
        const voice = BOT_VOICES.find((each) => each.id === id);
        if (!voice) return;
        // A tap on the one that speaks only stops it, unless it was not saved: then its row asks for this tap.
        // Any other tap speaks and chooses.
        if (player.playing === id && chosen === id) {
          player.stop();
          return;
        }
        player.play(id, voice.sample[language]);
        void choose(id);
      },
    } : null,
  };
}
