// Compact right-hand rail shared by the direct pin control and action menu.
// Both controls use the same footprint/radius; the menu sits close to the row
// edge and the pin follows without a gap between their hit areas.
export const SESSION_ROW_ACTION_BUTTON_CLASS = 'size-5 rounded-md';
export const SESSION_ROW_PIN_POSITION_CLASS = 'right-5';
export const SESSION_ROW_MENU_POSITION_CLASS = 'right-0';

// The desktop session row's left inset, and the one owner of it. Selection uses
// `session-row-selected` (inset hairline rim, no left border), so the status dot
// and title keep one 26px X coordinate across resting, hovered, and selected rows.
export const SESSION_ROW_INDENT_CLASS = 'pl-[26px]';

// A running session's dot pulses, so the user can see which session is working
// while reading another chat. `animate-pulse` is a ~2s opacity cycle that keeps
// the dot visible throughout and moves no geometry; under reduced motion the
// dot falls back to its static status colour. Shared by the desktop sidebar and
// the mobile session list so the two surfaces cannot drift apart.
export const SESSION_STATUS_DOT_MOTION_CLASS = 'animate-pulse motion-reduce:animate-none';
