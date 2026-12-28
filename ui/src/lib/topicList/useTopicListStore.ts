import { useCallback, useEffect, useMemo, useState } from 'react';

import { createTopicListSource, type TopicListSource } from './source';
import { EMPTY_TOPIC_STATE, layMoves, type TopicState } from './state';
import type { TopicPlace } from './types';

const NO_MOVES: ReadonlyMap<string, TopicPlace> = new Map();

/** The one list for the provider that holds it: its source for this document, which
 *  the provider connects to itself, and the list to draw. */
export function useTopicListStore(): {
  source: TopicListSource;
  shown: TopicState;
  draw: (state: TopicState, moves: ReadonlyMap<string, TopicPlace>) => void;
} {
  const [drawn, setDrawn] = useState({ state: EMPTY_TOPIC_STATE, moves: NO_MOVES });
  const [source] = useState(createTopicListSource);
  const draw = useCallback((state: TopicState, moves: ReadonlyMap<string, TopicPlace>) => setDrawn({ state, moves }), []);
  const shown = useMemo(() => layMoves(drawn.state, drawn.moves), [drawn]);

  useEffect(() => {
    const onHidden = () => {
      if (document.visibilityState === 'hidden') source.storeNow();
    };
    document.addEventListener('visibilitychange', onHidden);
    return () => {
      document.removeEventListener('visibilitychange', onHidden);
      source.dispose();
    };
  }, [source]);

  return { source, shown, draw };
}
