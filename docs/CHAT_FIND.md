# Find in Conversation

Search text within the currently open Workbench conversation without leaving your place or disturbing an unsent draft.

## Opening Find

- **Desktop**: Press `Cmd+F` (macOS) or `Ctrl+F` (Windows / Linux) while the conversation is focused, or open the session `⋯` menu and choose **Find in conversation**.
  - The shortcut is scoped to the active chat surface; outside a conversation (or while viewing a Show Page or modal), browser find behaves normally.
- **Phone / narrow screens**: Open the session `⋯` menu and tap **Find in conversation**.

## Navigating matches

- Matches in the visible transcript highlight as you type, with the active match emphasized and passive matches softly tinted.
- Press `Enter` (or click **Next**) to move to the next match; press `Shift+Enter` (or click **Previous**) to move to the previous match. Both wrap around at the ends of the conversation.
- IME composition is buffered so intermediate pinyin or kana keystrokes do not trigger premature stepping or closing.
- When there are no matches, the counter shows **No matches** without altering your scroll position.

## Searching older history

- Find searches the entire conversation, including messages older than the currently loaded transcript window.
- Stepping to a match outside the loaded window loads the surrounding history slice on demand and shows a **Loading earlier messages…** indicator while fetching.
- Once loaded, the client highlights and reconciles exact match counts against the rendered message content.

## Closing and returning to where you were

- Press `Esc` or click **Close** to exit Find.
- Closing Find restores your pre-Find reading position (including paginated windows) and focus, and leaves any unsent composer draft untouched.
- Sending a message, clicking a quick reply, jumping to latest, or following a message deep link cancels any pending Find history load and hands transcript control back to the conversation.
