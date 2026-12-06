// Proposed: Settings · General · Appearance gains text size — two cards under the theme cards.
//
// Two numbers, because the app has two kinds of text and they are read differently:
//
//   界面字号 / Interface text size — the chrome: sidebar, settings, buttons, menus, fields.
//     The interface has no single font size to raise. It is a scale: 10 / 11 / 12 / 13 / 14 / 15px
//     across ~1800 call sites, almost all absolute px, none of them rem. Raising only the glyphs
//     would leave every row height, icon, and pad where it was, so an 18px label lands in a 28px
//     menu row and clips — exactly what this setting exists to avoid. So the number is the scale's
//     anchor (13px, the primary interactive label today) and the interface renders at value / 13,
//     text and the boxes around it together. At 13 nothing moves; at 18 everything is 1.38x.
//
//   内容字号 / Message text size — the conversation: the agent's replies and your own messages.
//     This one is a real font size, and it already ships (`ui.chat_message_font_size`, 12-20,
//     default 14), today under Settings · Messaging as "聊天消息字号". This design MOVES it here
//     rather than adding a second control: two numbers for one piece of text is not a choice,
//     it is a bug waiting to be reported.
//
// Both are per device, like the theme: the font size that suits a 27" display is not the one that
// suits a laptop, and the same account uses both.
import { useTranslation } from 'react-i18next';

import { SettingsPanel, CompactField } from '@/components/settings/SettingsPrimitives';
import { Button } from '@/components/ui/button';

import { useDraft } from './draft';

/** The interface scale's anchor: the size of a primary interactive label today (settings rows,
 *  menu items, fields). Picking a value IS picking what "no change" means, so it is the one the
 *  app already renders. */
export const UI_FONT_DEFAULT = 13;
export const UI_FONT_MIN = 12;
export const UI_FONT_MAX = 18;

/** Shipped today as `ui.chat_message_font_size` (src/lib/chatDisplay.ts). Kept exactly: the bounds
 *  are already enforced, already tested, and already in people's configs. */
export const CONTENT_FONT_DEFAULT = 14;
export const CONTENT_FONT_MIN = 12;
export const CONTENT_FONT_MAX = 20;

export type TextSizeValues = { ui: number; content: number };

// Not exported: a module that exports components may also export constants, but only literal ones
// (react-refresh/only-export-components). Nothing outside this file needs the pair anyway — the two
// numbers above are the shared contract.
const TEXT_SIZE_DEFAULTS: TextSizeValues = {
  ui: UI_FONT_DEFAULT,
  content: CONTENT_FONT_DEFAULT,
};

type SettingProps = {
  title: string;
  description: string;
  value: number;
  min: number;
  max: number;
  atDefault: boolean;
};

/**
 * One size, as one preference card — the shape every other setting on this page already has
 * (Language is this exact card: title, description, control on the right). Drawing the two sizes as
 * two cards rather than two rows inside one card is what keeps this proposal free of invented
 * layout: `SettingsPanel` owns the title size, the description size, and the gap between them, so
 * the design proposes a setting rather than a new way to draw settings.
 *
 * The control is the CompactField + `px` the shipped Messaging page already uses for 内容字号, so
 * moving that setting changes where it lives, not what it looks like.
 *
 * `恢复默认` stays mounted and disables itself at the default rather than appearing on first edit:
 * a button that materialises under the pointer moves the field you are still typing in. Disabled it
 * also answers "what was the default?" without being pressed — it is the only place that says so.
 */
const TextSizeSetting: React.FC<SettingProps> = ({ title, description, value, min, max, atDefault }) => {
  const d = useDraft();
  return (
    <SettingsPanel
      variant="preference"
      title={title}
      description={description}
      actions={(
        <div className="flex items-center gap-2">
          <CompactField
            type="number"
            aria-label={title}
            min={min}
            max={max}
            step={1}
            inputMode="numeric"
            readOnly
            value={value}
            className="w-20 text-center font-mono"
          />
          {/* The px suffix exactly as SettingsMessagingPage draws it beside this same field. */}
          <span className="font-mono text-[11px] text-muted">px</span>
          <Button variant="ghost" size="xs" className="h-9" disabled={atDefault}>
            {d('恢复默认', 'Reset')}
          </Button>
        </div>
      )}
    />
  );
};

/** The two cards, in order, under the theme cards in Appearance. */
export const TextSizeCards: React.FC<{ values?: TextSizeValues }> = ({ values = TEXT_SIZE_DEFAULTS }) => {
  const d = useDraft();
  useTranslation();
  return (
    <>
      <TextSizeSetting
        title={d('界面字号', 'Interface text size')}
        description={d(
          '侧栏、设置、按钮、菜单和输入框，文字和控件一起缩放。',
          'The sidebar, settings, buttons, menus, and fields: text and controls scale together.',
        )}
        value={values.ui}
        min={UI_FONT_MIN}
        max={UI_FONT_MAX}
        atDefault={values.ui === UI_FONT_DEFAULT}
      />
      <TextSizeSetting
        title={d('内容字号', 'Message text size')}
        description={d(
          '对话里 Agent 的回复和你自己的消息，代码块和行内代码同比例缩放。',
          "The agent's replies and your own messages. Code scales with them.",
        )}
        value={values.content}
        min={CONTENT_FONT_MIN}
        max={CONTENT_FONT_MAX}
        atDefault={values.content === CONTENT_FONT_DEFAULT}
      />
    </>
  );
};

/**
 * What 界面字号 does, drawn by doing it: the interface renders at `px / 13`.
 *
 * `zoom` rather than a font-size on the root, because the root font size moves nothing here — the
 * app's sizes are absolute px, not rem — and because scaling the text alone is what breaks layout
 * at the top of the range. A frame under this wrapper is the shipped UI at that setting, not a
 * drawing of it.
 *
 * The one surface this scale must not reach is the message body: 内容字号 names a px and has to
 * deliver that px, whatever the interface is set to. So the implementation divides it back out —
 * the bubble's size is `calc(<内容字号>px / <界面字号 / 13>)` — and the two settings stay
 * independent, which is what the Settings card promises by offering them as two numbers.
 */
export const InterfaceScale: React.FC<{ px: number; children: React.ReactNode }> = ({ px, children }) => (
  <div className="h-full w-full" style={{ zoom: px / UI_FONT_DEFAULT }}>
    {children}
  </div>
);
