// The corner of one bubble, with the emojis at hand below it: what stands there is what the buttons put there. And one
// whose words get an emoji: over the end of a line, through bold, and in a table that is wider than its bubble.
import { useState } from 'react';
import { createRoot } from 'react-dom/client';

import '../../src/i18n';
import '../../src/index.css';
import { MessageMarks } from '../../src/components/workbench/MessageMarks';
import { afterMyTap, withTapped } from '../../src/lib/reactions';
import { AT_HAND } from '../../src/lib/reactionEmojis';
import type { MessageMark, MessageReaction, WorkbenchMessage } from '../../src/context/ApiContext';
import { Markdown } from '../../src/components/ui/markdown';
import { WordMarks } from '../../src/components/workbench/WordMarks';

const WORDS = 'Look at the **title** first, only two words, and keep the end, or drop the end?\n\n| Tea | From |\n| --- | --- |\n| GreenteafromthehillsandfromnowhereelseatallGreentea | Assam |';
const on = (text: string, nth = 0): MessageMark => ({ emoji: AT_HAND[4], by: 'user', mine: true, text, nth });

export function Fixture() {
  const [reactions, setReactions] = useState<MessageReaction[]>([{ emoji: AT_HAND[0], by: 'user' }]);
  const tap = (emoji: string) => setReactions((had) => withTapped({ reactions: had }, { words: null, emoji: afterMyTap({ reactions: had }, emoji) }).reactions);
  const [marks, setMarks] = useState<MessageMark[]>([]);
  return (
    <main className="p-10">
      <div data-message-id="one" className="flex">
        <div data-message-bubble="" className="relative rounded-2xl border border-edge px-4 py-3">
          The pictures are in.
          <MessageMarks own={false} reactions={reactions} onReact={tap} />
        </div>
      </div>
      <div data-testid="hand" className="mt-10 flex gap-2">
        {AT_HAND.map((emoji) => (
          <button key={emoji} type="button" className="size-11" onClick={() => tap(emoji)}>{emoji}</button>
        ))}
      </div>
      <div data-message-id="two" className="mt-10 w-80">
        <div data-message-bubble="" className="relative rounded-2xl border border-edge px-4 py-3 text-sm">
          <Markdown content={WORDS} />
          <WordMarks message={{ id: 'two', author: 'agent', text: WORDS, marks } as WorkbenchMessage} canReact />
        </div>
      </div>
      <button type="button" className="mt-4 size-11" data-testid="mark" onClick={() => setMarks([on('title first, only two words, and keep the end, or'), on('the end', 1), on('Assam')])}>+</button>
    </main>
  );
}

createRoot(document.getElementById('root')!).render(<Fixture />);
