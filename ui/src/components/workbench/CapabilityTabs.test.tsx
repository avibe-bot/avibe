// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it } from 'vitest';

import { CapabilityTabs } from './CapabilityTabs';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '../../context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';

afterEach(cleanup);

function renderStrip(context: InstanceAuthorizationValue, path = '/agents') {
  return render(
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

const viewer: InstanceAuthorizationValue = {
  remote: true,
  instanceKind: null,
  instanceRole: 'viewer',
  capabilities: {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_read_instance: true,
    can_use_show_pages: true,
  },
};

describe('CapabilityTabs', () => {
  it('renders the four Abilities entries in exact order with no Harness tab', () => {
    renderStrip(localOwner, '/agents');
    const links = screen.getAllByRole('link');
    expect(links.map((el) => el.getAttribute('href'))).toEqual([
      '/agents',
      '/contacts',
      '/skills',
      '/vaults',
    ]);
    expect(links.map((el) => el.textContent)).toEqual([
      'nav.abilities.intelligence',
      'nav.abilities.contacts',
      'nav.abilities.skills',
      'nav.abilities.vaults',
    ]);
  });

  it('lights the right entry on every Abilities page and sub-page (/harness -> Contacts, /balance/:id -> Intelligence)', () => {
    const cases: Array<[string, string]> = [
      ['/agents', '/agents'],
      ['/agents?tab=running', '/agents'],
      ['/balance/bal_relay', '/agents'],
      ['/contacts', '/contacts'],
      ['/contacts/main', '/contacts'],
      ['/harness', '/contacts'],
      ['/harness?tab=runs', '/contacts'],
      ['/skills', '/skills'],
      ['/vaults', '/vaults'],
    ];

    for (const [path, expectedHref] of cases) {
      const view = renderStrip(localOwner, path);
      const current = screen
        .getAllByRole('link')
        .filter((el) => el.getAttribute('aria-current') === 'page');
      expect(current.map((el) => el.getAttribute('href')), path).toEqual([expectedHref]);
      view.unmount();
    }
  });

  it('shows only Intelligence and Contacts to a viewer, and hides entries a member cannot open', () => {
    const v = renderStrip(viewer, '/contacts');
    expect(screen.getAllByRole('link').map((el) => el.getAttribute('href'))).toEqual([
      '/agents',
      '/contacts',
    ]);
    v.unmount();

    const restrictedMember: InstanceAuthorizationValue = {
      ...localOwner,
      remote: true,
      instanceRole: 'member',
      capabilities: {
        ...OWNER_INSTANCE_CAPABILITIES,
        is_instance_owner: false,
        can_manage_instance: false,
        can_use_vault_secrets: false,
      },
    };
    renderStrip(restrictedMember, '/agents');
    expect(screen.getAllByRole('link').map((el) => el.getAttribute('href'))).toEqual([
      '/agents',
      '/contacts',
      '/skills',
    ]);
  });

  it('fades overflowing edges as the strip scrolls horizontally', () => {
    const { container } = renderStrip(localOwner, '/agents');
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
