// Settings · General with the proposed Text size card, in place: the shipped page renders for real
// and the card sits directly under Appearance, where it ships.
//
// Panels this design does not touch are hidden rather than redrawn, and how many are hidden follows
// what a frame has to show. Nothing here replaces a shipped component — every panel on screen is the
// shipped one, reading the shipped config.
//
//   `page`        Language, Appearance, and the card: where it lands among the preferences above it.
//   `appearance`  Appearance and the card. At 18px the viewport holds less, so the frames that draw
//                 the interface range spend their height on the two panels the range is about.
//   `card`        The card alone, for a 390px phone, where the panels above it are a scroll away and
//                 the question is how one row folds at that width.
import { SettingsGeneralPage } from '@/components/settings/SettingsGeneralPage';

import { TextSizeCard, type TextSizeValues } from '../../kit/text-size';

export type TextSizeFocus = 'page' | 'appearance' | 'card';

const hidden = (focus: TextSizeFocus) => {
  const rules = ['[data-text-size-frame] div.gap-6 > *:nth-child(n+3) { display: none; }'];
  if (focus !== 'page') rules.push('[data-text-size-frame] div.gap-6 > section:nth-of-type(1) { display: none; }');
  if (focus === 'card') rules.push('[data-text-size-frame] div.gap-6 > section:nth-of-type(2) { display: none; }');
  return rules.join('\n');
};

export const GeneralWithTextSize: React.FC<{ values?: TextSizeValues; focus?: TextSizeFocus }> = ({
  values,
  focus = 'page',
}) => (
  <div data-text-size-frame>
    <style>{hidden(focus)}</style>
    <SettingsGeneralPage />
    {/* 24px, the gap the page keeps between its own panels. */}
    <div className="mt-6">
      <TextSizeCard values={values} />
    </div>
  </div>
);
