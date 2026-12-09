/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { AgentGraphSearch } from './AgentGraphSearch';
import type { AgentGraphNode } from '../../lib/agentGraph';
import type { GraphSearchResult } from '../../lib/graphSearch';

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

Element.prototype.scrollIntoView = vi.fn();

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

const sampleResult: GraphSearchResult = {
  kind: 'node',
  id: 'ses_alpha123',
  rank: 0,
  node: {
    session_id: 'ses_alpha123',
    title: 'Alpha task',
    status: 'running',
  } as AgentGraphNode,
};

describe('AgentGraphSearch IME keydown guard', () => {
  it('ignores Enter during IME composition (isComposing and Safari keyCode 229) and selects on normal Enter', () => {
    const onSelect = vi.fn();
    render(
      <AgentGraphSearch
        query="alpha"
        onQueryChange={vi.fn()}
        results={[sampleResult]}
        onFocus={vi.fn()}
        onSelect={onSelect}
        loading={false}
        isOutsideFilters={() => false}
      />,
    );

    const input = screen.getByRole('combobox');
    fireEvent.focus(input);
    expect(screen.getByRole('listbox')).toBeTruthy();

    fireEvent.keyDown(input, { key: 'Enter', isComposing: true });
    fireEvent.keyDown(input, { key: 'Enter', keyCode: 229, isComposing: false });
    expect(onSelect).not.toHaveBeenCalled();
    expect(screen.getByRole('listbox')).toBeTruthy();

    fireEvent.keyDown(input, { key: 'Enter' });
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect).toHaveBeenCalledWith(sampleResult);
  });

  it('uses selected-glass on the active option and omits left accent borders on trigger rows', () => {
    const triggerResult: GraphSearchResult = {
      kind: 'trigger',
      id: 'trg_nightly',
      rank: 1,
      trigger: { name: 'Nightly build' } as Extract<GraphSearchResult, { kind: 'trigger' }>['trigger'],
    };
    render(
      <AgentGraphSearch
        query="nightly"
        onQueryChange={vi.fn()}
        results={[sampleResult, triggerResult]}
        onFocus={vi.fn()}
        onSelect={vi.fn()}
        loading={false}
        isOutsideFilters={() => false}
      />,
    );

    const input = screen.getByRole('combobox');
    fireEvent.focus(input);
    const options = screen.getAllByRole('option');
    expect(options[0].className).toContain('selected-glass');
    expect(options[1].className).not.toContain('border-l-2');
    expect(options[1].className).not.toContain('selected-glass');
  });
});
