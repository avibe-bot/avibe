// The sheet of voices over an empty page, for agents/partner-voice.
import { useTranslation } from 'react-i18next';

import { VoiceSheet, type VoiceSheetProps } from '@/components/workbench/bots/VoiceSheet';
import { BOT_VOICES, DEFAULT_BOT_VOICE } from '@/lib/botVoices';

import { consolePageClass } from '../skills/fixtures';

const noop = () => undefined;

export function PartnerVoiceScene(props: Partial<VoiceSheetProps>) {
  const { t } = useTranslation();
  return (
    <div className={consolePageClass}>
      <VoiceSheet
        open
        onOpenChange={noop}
        partner={t('bots.mainDefaultName')}
        voices={BOT_VOICES.map(({ id, key }) => ({
          id,
          name: t(`bots.voice.names.${key}`),
          words: t(`bots.voice.words.${key}`),
          isDefault: id === DEFAULT_BOT_VOICE,
        }))}
        chosen={DEFAULT_BOT_VOICE}
        playing={null}
        failed={null}
        hardware
        onTap={noop}
        {...props}
      />
    </div>
  );
}
