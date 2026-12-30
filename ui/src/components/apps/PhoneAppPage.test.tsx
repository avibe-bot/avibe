/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';

import { PhoneAppPage } from './PhoneAppPage';

vi.mock('react-i18next', async (load) => ({ ...(await load<object>()), useTranslation: () => ({ t: (key: string) => key }) }));
afterEach(cleanup);

const page = (phone: boolean) => (
  <MemoryRouter><PhoneAppPage appId="preview" phone={phone}><input aria-label="body" /></PhoneAppPage></MemoryRouter>
);

it('puts the header above the body on a phone, and keeps the body when the window crosses the breakpoint', () => {
  const view = render(page(true));
  const header = screen.getByRole('banner');
  expect(header.className).toContain('pt-[env(safe-area-inset-top)]');
  expect(header.textContent).toBe('apps.preview.label');
  expect(screen.getByRole('button', { name: 'common.back' })).toBeTruthy();
  const body = screen.getByLabelText<HTMLInputElement>('body');
  fireEvent.change(body, { target: { value: 'page 7' } });
  view.rerender(page(false));
  expect(screen.queryByRole('banner')).toBeNull();
  expect(screen.getByLabelText('body')).toBe(body);
  view.rerender(page(true));
  expect(screen.getByLabelText<HTMLInputElement>('body').value).toBe('page 7');
});
