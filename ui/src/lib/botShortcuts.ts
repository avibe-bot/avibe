import { isApplePlatform } from './platform';

type BotShortcutEvent = Pick<KeyboardEvent, 'altKey' | 'ctrlKey' | 'metaKey' | 'shiftKey' | 'code'>;

/** The sidebar's current order is the only numbering source. */
export function botIndexFromShortcut(event: BotShortcutEvent, apple = isApplePlatform()): number | null {
  if (event.altKey || event.shiftKey) return null;
  if (apple ? !event.metaKey || event.ctrlKey : !event.ctrlKey || event.metaKey) return null;
  const match = /^Digit([1-9])$/.exec(event.code);
  return match ? Number(match[1]) - 1 : null;
}

export function botFromShortcut<T>(bots: readonly T[], event: BotShortcutEvent, apple = isApplePlatform()): T | undefined {
  const index = botIndexFromShortcut(event, apple);
  return index === null ? undefined : bots[index];
}

export function botShortcutLabel(index: number, apple = isApplePlatform()): string | undefined {
  return index >= 0 && index < 9 ? `${apple ? '⌘' : 'Ctrl+'}${index + 1}` : undefined;
}

/** Reveal after a 150ms modifier-only hold; another key cancels until the next fresh press. */
export function bindBotShortcutReveal(
  target: Window,
  reveal: (visible: boolean) => void,
  blocked: (event: KeyboardEvent) => boolean,
  apple = isApplePlatform(),
): () => void {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let held = false;
  const cancel = () => {
    clearTimeout(timer);
    timer = undefined;
    reveal(false);
  };
  const down = (event: KeyboardEvent) => {
    const modifier = apple ? /^Meta(Left|Right)$/ : /^Control(Left|Right)$/;
    const alone = apple
      ? event.metaKey && !event.ctrlKey
      : event.ctrlKey && !event.metaKey;
    if (!modifier.test(event.code) || !alone || event.altKey || event.shiftKey || blocked(event)) {
      cancel();
      return;
    }
    if (held || event.repeat) return;
    held = true;
    timer = setTimeout(() => {
      timer = undefined;
      if (!blocked(event)) reveal(true);
    }, 150);
  };
  const up = (event: KeyboardEvent) => {
    if (apple ? !event.metaKey : !event.ctrlKey) {
      held = false;
      cancel();
    }
  };
  const reset = () => {
    held = false;
    cancel();
  };
  target.addEventListener('keydown', down);
  target.addEventListener('keyup', up);
  target.addEventListener('blur', reset);
  target.document.addEventListener('visibilitychange', reset);
  return () => {
    clearTimeout(timer);
    target.removeEventListener('keydown', down);
    target.removeEventListener('keyup', up);
    target.removeEventListener('blur', reset);
    target.document.removeEventListener('visibilitychange', reset);
  };
}
