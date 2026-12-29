// @vitest-environment jsdom
// Pointer drag contracts for the shared PointerSortableList and the three Model Hub lists:
// order after drop, Escape restores order and keeps dialogs open, one reorder per drag,
// disabled/inert states never drag, and root data-dragging clears on all four ends.
import * as React from 'react';
import { useDndMonitor } from '@dnd-kit/core';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ToastProvider } from '@/context/ToastProvider';
import i18n from '@/i18n';
import { DRAGGING_ATTRIBUTE } from '@/lib/dragCursor';
import { blankBackendModel } from './backendCatalog';
import { BackendModelCatalogDialog } from './BackendModelCatalogDialog';
import { createSourceCollectionReadAuthority } from './collectionReadAuthority';
import { modelsApi } from './modelsApi';
import { readyRegion } from './regionRead';
import { RouteChainDialog } from './RouteChainDialog';
import { PointerSortableList, PointerSortableRow } from './SortableOrderList';
import { SourceOrderDrawer } from './SourceOrderDrawer';
import type { AgentChain, AgentSupply, BackendModel, RouteHop, Source } from './types';

const ROW_HEIGHT = 56;

const makeSource = (id: string, displayName: string): Source => ({
  id,
  last_discovered_at: null,
  kind: 'api_key',
  vendor: 'anthropic',
  display_name: displayName,
  protocol: 'anthropic',
  supply_channel: 'hub',
  billing: 'metered',
  state: { status: 'active', retry_at: null, detail_key: null },
  models: [{ id: 'claude-opus-5', origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null }],
});

const makeModel = (id: string, overrides: Partial<BackendModel> = {}): BackendModel => ({
  ...blankBackendModel(),
  id,
  display_name: id,
  ...overrides,
});

function mockStackedRows(selector: string) {
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const list = [...document.querySelectorAll<HTMLElement>(selector)];
    const row = this.closest(selector);
    if (row) {
      const idx = list.indexOf(row as HTMLElement);
      if (idx >= 0) return new DOMRect(0, idx * ROW_HEIGHT, 320, ROW_HEIGHT);
    }
    return new DOMRect(0, 0, 320, ROW_HEIGHT);
  });
}

function startMouseDrag(handle: HTMLElement, fromIndex: number) {
  const startY = fromIndex * ROW_HEIGHT + ROW_HEIGHT / 2;
  act(() => {
    fireEvent.mouseDown(handle, { button: 0, clientX: 20, clientY: startY });
    // Exceed MouseSensor's 6px activation distance.
    fireEvent.mouseMove(document, { clientX: 20, clientY: startY + 12 });
  });
}

function moveMouseToRow(targetIndex: number) {
  act(() => {
    fireEvent.mouseMove(document, { clientX: 20, clientY: targetIndex * ROW_HEIGHT + ROW_HEIGHT / 2 });
  });
}

function dropMouse(targetIndex: number) {
  act(() => {
    fireEvent.mouseUp(document, { clientX: 20, clientY: targetIndex * ROW_HEIGHT + ROW_HEIGHT / 2 });
  });
}

afterEach(() => {
  cleanup();
  document.documentElement.removeAttribute(DRAGGING_ATTRIBUTE);
  vi.restoreAllMocks();
});

describe('PointerSortableList drag lifecycle', () => {
  beforeEach(() => {
    mockStackedRows('[data-test-row]');
  });

  function DragCancelSpy({ onCancel }: { onCancel: () => void }) {
    useDndMonitor({ onDragCancel: onCancel });
    return null;
  }

  function Harness({
    initial = ['a', 'b', 'c'],
    disabled = false,
    onReorder,
    onDragCancel,
    draggingRef,
  }: {
    initial?: string[];
    disabled?: boolean;
    onReorder: (from: number, to: number) => void;
    onDragCancel?: () => void;
    draggingRef?: React.MutableRefObject<boolean>;
  }) {
    const [items, setItems] = React.useState(initial);
    return (
      <PointerSortableList
        items={items}
        draggingRef={draggingRef}
        onReorder={(from, to) => {
          onReorder(from, to);
          setItems((current) => {
            const next = [...current];
            next.splice(to, 0, ...next.splice(from, 1));
            return next;
          });
        }}
      >
        {onDragCancel && <DragCancelSpy onCancel={onDragCancel} />}
        <ul>
          {items.map((id) => (
            <PointerSortableRow key={id} id={id} disabled={disabled} rowAttrs={{ 'data-test-row': id }}>
              {(handle) => (
                <button
                  ref={handle.ref}
                  type="button"
                  disabled={disabled}
                  data-drag-handle={handle['data-drag-handle']}
                  onMouseDown={handle.onMouseDown}
                  onTouchStart={handle.onTouchStart}
                  onPointerDown={handle.onPointerDown}
                >
                  {id}
                </button>
              )}
            </PointerSortableRow>
          ))}
        </ul>
      </PointerSortableList>
    );
  }

  it('commits the new order once on drop and clears data-dragging', () => {
    const onReorder = vi.fn();
    render(<Harness onReorder={onReorder} />);

    const handleA = screen.getByRole('button', { name: 'a' });
    startMouseDrag(handleA, 0);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);

    // Crossing intermediate rows never calls onReorder before drop.
    moveMouseToRow(1);
    moveMouseToRow(2);
    expect(onReorder).not.toHaveBeenCalled();

    dropMouse(2);
    expect(onReorder).toHaveBeenCalledTimes(1);
    expect(onReorder).toHaveBeenCalledWith(0, 2);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
    expect(screen.getAllByRole('button').map((node) => node.textContent)).toEqual(['b', 'c', 'a']);
  });

  it('restores the old order and clears data-dragging on Escape', () => {
    const onReorder = vi.fn();
    render(<Harness onReorder={onReorder} />);

    startMouseDrag(screen.getByRole('button', { name: 'a' }), 0);
    moveMouseToRow(2);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);

    act(() => {
      fireEvent.keyDown(document, { code: 'Escape', key: 'Escape' });
    });

    expect(onReorder).not.toHaveBeenCalled();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
    expect(screen.getAllByRole('button').map((node) => node.textContent)).toEqual(['a', 'b', 'c']);
  });

  it('cancels the drag and clears data-dragging on window blur without firing visibilitychange on window', () => {
    const onReorder = vi.fn();
    const onDragCancel = vi.fn();
    const windowVisibility = vi.fn();
    window.addEventListener('visibilitychange', windowVisibility, true);
    try {
      render(<Harness onReorder={onReorder} onDragCancel={onDragCancel} />);

      startMouseDrag(screen.getByRole('button', { name: 'a' }), 0);
      moveMouseToRow(2);
      expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);

      act(() => {
        window.dispatchEvent(new Event('blur'));
      });
      expect(onDragCancel).toHaveBeenCalledTimes(1);
      expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
      expect(windowVisibility).not.toHaveBeenCalled();

      // A later mouseup must not commit a stale drag.
      dropMouse(2);
      expect(onReorder).not.toHaveBeenCalled();
      expect(screen.getAllByRole('button').map((node) => node.textContent)).toEqual(['a', 'b', 'c']);
    } finally {
      window.removeEventListener('visibilitychange', windowVisibility, true);
    }
  });

  it('clears data-dragging when unmounted mid-drag', () => {
    const onReorder = vi.fn();
    const view = render(<Harness onReorder={onReorder} />);

    startMouseDrag(screen.getByRole('button', { name: 'a' }), 0);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);

    view.unmount();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
  });

  it('does not start a drag when disabled', () => {
    const onReorder = vi.fn();
    render(<Harness disabled onReorder={onReorder} />);

    const handleA = screen.getByRole('button', { name: 'a' });
    expect(handleA.hasAttribute('disabled')).toBe(true);
    startMouseDrag(handleA, 0);
    moveMouseToRow(2);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
    dropMouse(2);
    expect(onReorder).not.toHaveBeenCalled();
  });
});

describe('Model Hub dialogs pointer drag integration', () => {
  it('RouteChainDialog reorders through advanceInteraction on drop so Save and Cancel changes see it, and Escape keeps the dialog open', async () => {
    mockStackedRows('.model-hub-route-hop');
    const sources = [makeSource('src_a', 'Alpha'), makeSource('src_b', 'Beta')];
    const hops: RouteHop[] = [
      { source_id: 'src_a', model_id: 'claude-opus-5' },
      { source_id: 'src_b', model_id: 'claude-opus-5' },
    ];
    const chain: AgentChain = {
      contract_version: 23,
      backend: 'claude',
      model_id: 'claude-opus-5',
      manual_override: { hops },
      route_origin: 'manual',
      current: hops[0],
      supply_state: 'ok',
      chain: hops.map((hop) => ({ ...hop, channel: 'hub', health: 'healthy', runnable: true, reason: null, retry_at: null })),
    };
    const supply: AgentSupply = {
      backend: 'claude',
      cli_present: true,
      mode: 'hub',
      menu_kind: 'fixed',
      sources: { order: ['src_a', 'src_b'], eligibility: sources.map((s) => ({ source_id: s.id, eligible: true })) },
    };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
    vi.spyOn(modelsApi, 'getAgentProvenance').mockResolvedValue(null);
    const onClose = vi.fn();

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <RouteChainDialog
            selection={{ agent: supply, modelId: 'claude-opus-5', read: readyRegion(chain) }}
            sources={sources}
            onClose={onClose}
            readAgents={async () => ({ value: [supply], install: () => {} })}
            readSources={async () => ({ value: sources, install: () => {} })}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    const handles = await screen.findAllByRole('button', { name: 'Reorder this hop' });
    expect(handles[0].getAttribute('data-drag-handle')).toBe('hold');
    expect(handles[0].textContent).toContain('1');
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: 'Cancel changes' }).hasAttribute('disabled')).toBe(true);

    // Escape mid-drag cancels the drag without closing the dialog or dirtying the route.
    startMouseDrag(handles[0], 0);
    moveMouseToRow(1);
    act(() => {
      fireEvent.keyDown(document, { code: 'Escape', key: 'Escape' });
    });
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);

    // Drop commits the new order through advanceInteraction.
    startMouseDrag(handles[0], 0);
    moveMouseToRow(1);
    dropMouse(1);
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(false);
    expect(screen.getByRole('button', { name: 'Cancel changes' }).hasAttribute('disabled')).toBe(false);
    const names = [...document.querySelectorAll('[role="dialog"] .model-hub-route-list .model-hub-route-hop-name')].map((el) => el.textContent);
    expect(names).toEqual(['Beta', 'Alpha']);
    await waitFor(() => expect(document.querySelector('.model-hub-drag-overlay')).toBeNull());
  });

  it('RouteChainDialog marks a single-hop handle aria-disabled so it shows no hand and cannot drag', async () => {
    const sources = [makeSource('src_a', 'Alpha')];
    const hops: RouteHop[] = [{ source_id: 'src_a', model_id: 'claude-opus-5' }];
    const chain: AgentChain = {
      contract_version: 23,
      backend: 'claude',
      model_id: 'claude-opus-5',
      manual_override: { hops },
      route_origin: 'manual',
      current: hops[0],
      supply_state: 'ok',
      chain: hops.map((hop) => ({ ...hop, channel: 'hub', health: 'healthy', runnable: true, reason: null, retry_at: null })),
    };
    const supply: AgentSupply = {
      backend: 'claude',
      cli_present: true,
      mode: 'hub',
      menu_kind: 'fixed',
      sources: { order: ['src_a'], eligibility: [{ source_id: 'src_a', eligible: true }] },
    };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
    vi.spyOn(modelsApi, 'getAgentProvenance').mockResolvedValue(null);

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <RouteChainDialog
            selection={{ agent: supply, modelId: 'claude-opus-5', read: readyRegion(chain) }}
            sources={sources}
            onClose={() => {}}
            readAgents={async () => ({ value: [supply], install: () => {} })}
            readSources={async () => ({ value: sources, install: () => {} })}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    const handle = await screen.findByRole('button', { name: 'Reorder this hop' });
    expect(handle.getAttribute('aria-disabled')).toBe('true');
    startMouseDrag(handle, 0);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
  });

  it('SourceOrderDrawer writes order once on drop without saving mid-drag and disables handles when saving or inert', async () => {
    mockStackedRows('.model-hub-order-row--ordered');
    const sources = [makeSource('src_a', 'Primary'), makeSource('src_b', 'Backup'), makeSource('src_c', 'Third')];
    const supply: AgentSupply = {
      backend: 'claude',
      cli_present: true,
      mode: 'hub',
      menu_kind: 'fixed',
      sources: { order: ['src_a', 'src_b', 'src_c'], eligibility: sources.map((s) => ({ source_id: s.id, eligible: true })) },
    };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply);
    const put = vi.spyOn(modelsApi, 'putAgentSources').mockResolvedValue(supply);
    const sourceReads = createSourceCollectionReadAuthority({ listSources: async () => sources });

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <SourceOrderDrawer
            open
            agent={supply}
            sources={sources}
            onClose={() => {}}
            onSaved={() => {}}
            orderWrite={{ pending: false, track: async (work) => work() }}
            sourceReads={sourceReads}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    const handles = await screen.findAllByRole('button', { name: 'Reorder provider' });
    expect(handles[0].textContent).toContain('1');
    const saveButton = screen.getByRole('button', { name: 'Save default routing' });
    expect(saveButton.hasAttribute('disabled')).toBe(true);

    // Crossing row 1 and row 2 mid-drag does not enable Save or write until drop.
    startMouseDrag(handles[0], 0);
    moveMouseToRow(1);
    moveMouseToRow(2);
    expect(saveButton.hasAttribute('disabled')).toBe(true);
    expect(put).not.toHaveBeenCalled();

    dropMouse(2);
    expect(saveButton.hasAttribute('disabled')).toBe(false);
    expect(put).not.toHaveBeenCalled();
    const names = [...document.querySelectorAll('[role="dialog"] .model-hub-order-row--ordered .model-hub-order-name')].map((el) => el.textContent);
    expect(names).toEqual(['Backup', 'Third', 'Primary']);
    await waitFor(() => expect(document.querySelector('.model-hub-drag-overlay')).toBeNull());
  });

  it('BackendModelCatalogDialog disables dragging for a single movable model, while saving, and leaves locked rows without a handle', async () => {
    const locked = makeModel('default', { display_name: 'Default', locked: true, routeable: false });
    const solo = makeModel('alpha');
    const supply: AgentSupply = {
      backend: 'claude',
      cli_present: true,
      mode: 'hub',
      menu_kind: 'fixed',
      sources: { order: [], eligibility: [] },
      catalog_models: [locked, solo],
    };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply);

    render(
      <I18nextProvider i18n={i18n}>
        <ToastProvider>
          <BackendModelCatalogDialog
            open
            backend="claude"
            canReadSources
            sourceNames={{}}
            onClose={() => {}}
            onSaved={() => {}}
            onObserved={() => {}}
            catalogWrite={{ pending: false, track: async (work) => work() }}
          />
        </ToastProvider>
      </I18nextProvider>,
    );

    const handle = await screen.findByRole('button', { name: 'Reorder alpha' });
    expect(handle.getAttribute('data-drag-handle')).toBe('hold');
    expect(handle.hasAttribute('disabled')).toBe(true);
    expect(document.querySelector('.model-hub-catalog-row--locked [data-drag-handle]')).toBeNull();
    startMouseDrag(handle, 0);
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
    await waitFor(() => expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false));
  });
});
