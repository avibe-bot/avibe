// The corner of one bubble, with the emojis at hand below it: what stands there is what the buttons put there.
import { useState } from 'react';
import { createRoot } from 'react-dom/client';

import '../../src/i18n';
import '../../src/index.css';
import { MessageMarks } from '../../src/components/workbench/MessageMarks';
import { afterMyTap } from '../../src/lib/reactions';
import { AT_HAND } from '../../src/lib/reactionEmojis';
import type { MessageReaction } from '../../src/context/ApiContext';

export function Fixture() {
  const [reactions, setReactions] = useState<MessageReaction[]>([{ emoji: AT_HAND[0], by: 'user' }]);
  const tap = (emoji: string) => setReactions((had) => afterMyTap({ reactions: had }, emoji).reactions);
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
    </main>
  );
}

createRoot(document.getElementById('root')!).render(<Fixture />);
