// @vitest-environment jsdom
import { cleanup, fireEvent, render } from '@testing-library/react';
import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';

import { CapabilityTabs } from './CapabilityTabs';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '../../context/InstanceAuthorizationContext';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';

afterEach(cleanup);

function renderWith(context: InstanceAuthorizationValue, path = '/agents') {
  return renderToStaticMarkup(
    <InstanceAuthorizationContext.Provider value={context}>
      <MemoryRouter initialEntries={[path]}>
        <CapabilityTabs />
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

const localOwner: InstanceAuthorizationValue = {
  remote: false,
  instanceKind: null,
  instanceRole: 'owner',
  capabilities: OWNER_INSTANCE_CAPABILITIES,
};

describe('CapabilityTabs', () => {
  it('shows the Harness tab to a local owner', () => {
    const markup = renderWith(localOwner);
    expect(markup).toContain('workbench.modules.harness.title');
  });

  it('shows the Harness tab for an Editor', () => {
    const remoteOwner: InstanceAuthorizationValue = {
      ...localOwner,
      remote: true,
      instanceRole: 'member',
      capabilities: {
        ...OWNER_INSTANCE_CAPABILITIES,
        can_manage_instance: false,
        can_manage_access_members: false,
      },
    };
    const markup = renderWith(remoteOwner);
    expect(markup).toContain('workbench.modules.agents.title');
    expect(markup).toContain('workbench.modules.harness.title');
  });

  it('fades overflowing edges as the strip scrolls horizontally', () => {
    const { container } = render(
      <InstanceAuthorizationContext.Provider value={localOwner}>
        <MemoryRouter initialEntries={['/agents']}>
          <CapabilityTabs />
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    const scroller = container.firstElementChild as HTMLDivElement;
    let scrollLeft = 0;
    Object.defineProperty(scroller, 'clientWidth', { configurable: true, value: 390 });
    Object.defineProperty(scroller, 'scrollWidth', { configurable: true, value: 440 });
    Object.defineProperty(scroller, 'scrollLeft', {
      configurable: true,
      get: () => scrollLeft,
      set: (value: number) => { scrollLeft = value; },
    });

    fireEvent.scroll(scroller);
    expect(scroller.className).toContain('capability-tabs-fade-right');
    expect(scroller.className).not.toContain('capability-tabs-fade-left');

    scrollLeft = 20;
    fireEvent.scroll(scroller);
    expect(scroller.className).toContain('capability-tabs-fade-both');

    scrollLeft = 50;
    fireEvent.scroll(scroller);
    expect(scroller.className).toContain('capability-tabs-fade-left');
    expect(scroller.className).not.toContain('capability-tabs-fade-right');
  });
});
