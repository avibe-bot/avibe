// @vitest-environment jsdom
import { useEffect } from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

afterEach(() => { cleanup(); vi.resetModules(); });

it.each(['before', 'while', 'after'])('is heard when it was said %s the page was drawn', async (when) => {
  vi.resetModules();
  const { announceDevicesWaiting, useDevicesWaitingAnnounced } = await import('./devicesWaiting');
  // What is inside has its effects before the page around it: there the stream may speak before the page listens.
  const Stream = () => { useEffect(() => { if (when === 'while') announceDevicesWaiting(); }, []); return null; };
  const Page = () => <>{useDevicesWaitingAnnounced() ? 'somebody waits' : 'nobody'}<Stream /></>;
  if (when === 'before') announceDevicesWaiting();
  render(<Page />);
  if (when === 'after') { expect(screen.getByText('nobody')).toBeTruthy(); announceDevicesWaiting(); }
  expect(await screen.findByText('somebody waits')).toBeTruthy();
});
