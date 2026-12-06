// Settings · General with the two proposed text size cards, in place: the shipped page renders for
// real and the cards sit directly under Appearance, where they ship.
//
// Panels this design does not touch are hidden rather than redrawn, and how many are hidden follows
// what a frame has to show. Nothing here replaces a shipped component — every panel on screen is the
// shipped one, reading the shipped config.
//
//   `page`        Language, Appearance, and the cards: where they land among the preferences above.
//   `appearance`  Appearance and the cards. At 18px the viewport holds less, so the frames that draw
//                 the interface range spend their height on the panels the range is about.
//   `card`        The two cards alone, for a 390px phone, where the panels above them are a scroll
//                 away and the question is how one card folds at that width.
import { SettingsGeneralPage } from '@/components/settings/SettingsGeneralPage';

import { TextSizeCards, type TextSizeValues } from '../../kit/text-size';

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
    {/* 24px, the gap the page keeps between its own panels, above and between the two cards.
        `space-y-6` rather than `flex flex-col gap-6` on purpose: the rules above address the page's
        own panel column by its `gap-6`, and a second one here would hide these cards too. */}
    <div className="mt-6 space-y-6">
      <TextSizeCards values={values} />
    </div>
  </div>
);
