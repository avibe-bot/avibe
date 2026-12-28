import { describe, expect, it } from 'vitest';

import {
  isAgentActivityBoundaryMessage,
  isBoundaryMessage,
  isDetachedCompletionMessage,
  isNotifyMessageType,
  isRetryableFailureNotice,
  isRetryDoneFailureNotice,
  isTerminalAgentMessage,
  isTranscriptMessage,
  shouldRefreshAgentActivityForMessage,
} from './chatMessageTypes';
import { messageTypeNames, specFor } from './messageTypes';

describe('isTranscriptMessage', () => {
  it('shows the rows the transcript has always shown, and hides process log', () => {
    for (const type of ['user', 'harness', 'output', 'result', 'notify', 'vault', 'error']) {
      expect(isTranscriptMessage({ type }), type).toBe(true);
    }
    for (const type of ['assistant', 'tool_call', 'draft', 'pending', 'silent', 'future_type']) {
      expect(isTranscriptMessage({ type }), type).toBe(false);
    }
  });

  it('shows an annotation, in either direction', () => {
    expect(isTranscriptMessage({ type: 'annotation' })).toBe(true);
  });

  // The back door this replaced. A forward annotation carries
  // ``metadata.source === 'show_page'`` from the moment it is queued, so the old
  // predicate showed it as a delivered bubble while the very same row was still
  // sitting in the queue strip waiting to be sent. Only the type changes when the
  // flush lands, and the type is now the only thing consulted.
  it('hides a queued annotation however it is dressed', () => {
    const queued = {
      type: 'queued',
      author: 'harness',
      source: 'harness',
      author_name: 'show_annotation',
      metadata: { source: 'show_page', show_event_type: 'human.annotation.created' },
      content: { annotation: { direction: 'user', action: 'created' } },
    };
    expect(isTranscriptMessage(queued)).toBe(false);
  });
});

describe('isNotifyMessageType', () => {
  it('renders current and legacy failure rows as notifications', () => {
    expect(isNotifyMessageType('notify')).toBe(true);
    expect(isNotifyMessageType('error')).toBe(true);
  });

  it('keeps agent results out of the notification treatment', () => {
    expect(isNotifyMessageType('result')).toBe(false);
    expect(isNotifyMessageType('assistant')).toBe(false);
  });
});

describe('isTerminalAgentMessage', () => {
  it('recognizes legacy errors and structured backend failures', () => {
    expect(isTerminalAgentMessage({ author: 'agent', type: 'error' })).toBe(true);
    expect(
      isTerminalAgentMessage({
        author: 'agent',
        type: 'notify',
        metadata: { event: 'backend_failure' },
      }),
    ).toBe(true);
  });

  it('keeps replies, ordinary notifications and user rows nonterminal', () => {
    // A Turn may reply more than once: a reply never ends it (docs/plans/reply-and-turn-end.md).
    expect(isTerminalAgentMessage({ author: 'agent', type: 'result' })).toBe(false);
    expect(isTerminalAgentMessage({ author: 'agent', type: 'output' })).toBe(false);
    expect(isTerminalAgentMessage({ author: 'agent', type: 'notify' })).toBe(false);
    expect(
      isTerminalAgentMessage({
        author: 'agent',
        type: 'notify',
        metadata: { event: 'activity_completed' },
      }),
    ).toBe(false);
    expect(isTerminalAgentMessage({ author: 'user', type: 'result' })).toBe(false);
  });

  it('never lets a detached legacy result settle the active turn', () => {
    for (const type of ['result', 'error', 'notify']) {
      expect(isTerminalAgentMessage({ author: 'agent', type, metadata: { detached: true } }), type).toBe(false);
    }
  });

  it('keeps replayed failure notices retryable without granting foreground authority', () => {
    const message = {
      author: 'agent', source: 'agent', type: 'notify',
      metadata: {
        event: 'backend_failure', replayed: true, detached: false,
        turn_id: 'interrupted-turn', failure_id: 'turn:interrupted-turn',
      },
    };
    expect(isTerminalAgentMessage(message)).toBe(false);
    expect(isAgentActivityBoundaryMessage(message)).toBe(false);
    expect(isDetachedCompletionMessage(message)).toBe(false);
    expect(isTranscriptMessage(message)).toBe(true);
    expect(isRetryableFailureNotice(message)).toBe(true);
    // Its message never reached the program and is sent again from its own row.
    expect(isRetryableFailureNotice({ ...message, metadata: { ...message.metadata, input_unsent: true } })).toBe(false);
    expect(shouldRefreshAgentActivityForMessage(message)).toBe(true);
    expect(isTerminalAgentMessage({
      ...message, metadata: { ...message.metadata, replayed: false },
    })).toBe(true);
    expect(isTerminalAgentMessage({ author: 'agent', type: 'result', metadata: { replayed: true } })).toBe(false);
  });
});

describe('isBoundaryMessage', () => {
  it('recognizes current output rows and legacy detached results', () => {
    expect(isBoundaryMessage({ type: 'output' })).toBe(true);
    expect(isBoundaryMessage({ type: 'result', metadata: { detached: true } })).toBe(true);
    expect(isBoundaryMessage({ type: 'result' })).toBe(false);
  });

  it('keeps every status-rendered type in its notification family when detached', () => {
    const statusTypes = messageTypeNames().filter((type) => specFor(type).render === 'status');
    expect(statusTypes.length).toBeGreaterThan(0);
    for (const type of statusTypes) {
      expect(isBoundaryMessage({ type, metadata: { detached: true } }), type).toBe(false);
    }
  });
});

describe('isAgentActivityBoundaryMessage', () => {
  it('advances Activity only for the catalog effective boundary and reply roles', () => {
    for (const type of messageTypeNames()) {
      const spec = specFor(type);
      for (const detached of [false, true]) {
        for (const event of [undefined, ...spec.terminalWhenEvents]) {
          const message = { type, metadata: { detached, event } };
          const isBoundary = (spec.activityRole === 'boundary' || spec.activityRole === 'reply')
            && !(detached && spec.detachedCompletion)
            && event === undefined;
          expect(isAgentActivityBoundaryMessage({ ...message, author: 'agent' }), type).toBe(isBoundary);
          expect(isAgentActivityBoundaryMessage({ ...message, author: 'user' }), type).toBe(false);
        }
      }
    }
  });
});

describe('isDetachedCompletionMessage', () => {
  it('classifies lifecycle provenance independently from presentation', () => {
    for (const type of ['result', 'error', 'notify']) {
      expect(isDetachedCompletionMessage({ type, metadata: { detached: true } }), type).toBe(true);
    }
    expect(isDetachedCompletionMessage({ type: 'output', metadata: { detached: true } })).toBe(false);
    expect(isDetachedCompletionMessage({ type: 'result' })).toBe(false);
  });
});

describe('shouldRefreshAgentActivityForMessage', () => {
  it('refreshes Activity groups for terminal replies and detached completions', () => {
    for (const type of ['output', 'result', 'error']) {
      expect(shouldRefreshAgentActivityForMessage({ author: 'agent', type }), type).toBe(true);
    }
    for (const type of ['result', 'error', 'notify']) {
      expect(
        shouldRefreshAgentActivityForMessage({ author: 'agent', type, metadata: { detached: true } }),
        type,
      ).toBe(true);
    }
  });

  it('ignores non-boundary process and user rows', () => {
    expect(shouldRefreshAgentActivityForMessage({ author: 'agent', type: 'assistant' })).toBe(false);
    expect(shouldRefreshAgentActivityForMessage({ author: 'user', type: 'result' })).toBe(false);
  });
});

describe('isRetryDoneFailureNotice', () => {
  const failure = {
    type: 'notify',
    author: 'agent',
    source: 'agent',
    metadata: { event: 'backend_failure', failure_id: 'fail_1', turn_id: 'turn_1' },
  };

  it('returns true only when a backend failure notice carries strict content.retry_done === true', () => {
    expect(isRetryDoneFailureNotice({ ...failure, content: { retry_done: true } })).toBe(true);
  });

  it('returns false when content.retry_done is absent, false, or non-boolean', () => {
    for (const content of [undefined, null, 'true', {}, { retry_done: false }, { retry_done: 'true' }, { retry_done: 1 }]) {
      expect(isRetryDoneFailureNotice({ ...failure, content })).toBe(false);
    }
  });

  it('returns false on rows that are not backend failure notices', () => {
    expect(isRetryDoneFailureNotice({ type: 'result', author: 'agent', source: 'agent', content: { retry_done: true } })).toBe(false);
    expect(isRetryDoneFailureNotice({ type: 'notify', author: 'agent', source: 'agent', metadata: { event: 'progress' }, content: { retry_done: true } })).toBe(false);
    expect(isRetryDoneFailureNotice({ ...failure, author: 'user', content: { retry_done: true } })).toBe(false);
    expect(isRetryDoneFailureNotice({ ...failure, metadata: { event: 'backend_failure' }, content: { retry_done: true } })).toBe(false);
  });
});
