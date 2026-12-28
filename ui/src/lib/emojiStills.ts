// Pictures of the common emojis, for a device without an emoji font of its own (src/assets/noto). A module by itself, so
// that a chat on any other device loads not even their names; the full set does, to know what it can offer.
const stills = import.meta.glob<string>('../assets/noto/*.webp', { eager: true, query: '?url&no-inline', import: 'default' });

/** A picture is named by its code points, some of them without the mark that asks for a picture. */
export function stillOf(emoji: string): string | undefined {
  const name = Array.from(emoji, (letter) => letter.codePointAt(0)!.toString(16)).join('_');
  return stills[`../assets/noto/${name}.webp`] ?? stills[`../assets/noto/${name.replace(/_fe0f/g, '')}.webp`];
}
