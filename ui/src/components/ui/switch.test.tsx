/* @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { Switch, SwitchTrack, type SwitchSize } from './switch';

afterEach(cleanup);

const SIZE_SPECS: Record<SwitchSize, { rail: string; thumb: string; on: string }> = {
  default: { rail: 'h-6 w-11 p-0.5', thumb: 'size-5', on: 'ml-5' },
  md: { rail: 'h-5 w-9 p-0.5', thumb: 'size-4', on: 'ml-4' },
  sm: { rail: 'h-4 w-7 p-0.5', thumb: 'size-3', on: 'ml-3' },
};

// Explicit square thumb + items-center avoids macOS WKWebView's flexbox + aspect-ratio +
// border-box padding bug (where an unsized stretched aspect-square child resolves against
// outer height and protrudes past the rail), while margin-based motion avoids transform
// compositor-layer subpixel drift at fractional zoom.
describe('Switch', () => {
  it.each([
    ['default', true], ['default', false],
    ['md', true], ['md', false],
    ['sm', true], ['sm', false],
  ] as const)('uses explicit square thumb centred in rail, moved by margin (%s, checked %s)', (size, checked) => {
    const onCheckedChange = vi.fn();
    render(
      <Switch
        size={size}
        checked={checked}
        disabled={checked}
        onCheckedChange={onCheckedChange}
        label="Ask"
      />,
    );
    const rail = screen.getByRole('switch', { name: 'Ask' });
    const thumb = rail.firstElementChild as HTMLElement;
    const spec = SIZE_SPECS[size];

    expect(rail.getAttribute('aria-checked')).toBe(String(checked));
    expect(rail.className).toContain('items-center');
    expect(rail.className).not.toContain('items-stretch');
    for (const token of spec.rail.split(' ')) {
      expect(rail.className).toContain(token);
    }
    expect(rail.className).toContain(checked ? 'bg-primary' : 'bg-border-strong');
    expect(rail.className).toContain('focus-visible:ring-2');

    expect(thumb.className).toContain('shrink-0');
    expect(thumb.className).toContain(spec.thumb);
    expect(thumb.className).toContain('transition-[margin]');
    expect(thumb.className).toContain(checked ? spec.on : 'ml-0');
    expect(thumb.className).not.toContain('aspect-square');
    expect(thumb.className).not.toMatch(/\btranslate-/);
  });

  it('calls onCheckedChange with toggled boolean when enabled, and ignores clicks when disabled', () => {
    const onCheckedChange = vi.fn();
    const { rerender } = render(
      <Switch checked={false} onCheckedChange={onCheckedChange} label="Feature" />,
    );
    fireEvent.click(screen.getByRole('switch', { name: 'Feature' }));
    expect(onCheckedChange).toHaveBeenCalledWith(true);

    onCheckedChange.mockClear();
    rerender(<Switch checked disabled onCheckedChange={onCheckedChange} label="Feature" />);
    fireEvent.click(screen.getByRole('switch', { name: 'Feature' }));
    expect(onCheckedChange).not.toHaveBeenCalled();
  });
});

describe('SwitchTrack', () => {
  it.each(['default', 'md', 'sm'] as const)('draws the same WebKit-safe structure for size=%s', (size) => {
    const { container, rerender } = render(<SwitchTrack size={size} checked />);
    const rail = container.firstElementChild as HTMLElement;
    const thumb = rail.firstElementChild as HTMLElement;
    const spec = SIZE_SPECS[size];

    expect(rail.getAttribute('aria-hidden')).toBe('true');
    expect(rail.className).toContain('items-center');
    expect(rail.className).not.toContain('items-stretch');
    expect(thumb.className).toContain('shrink-0');
    expect(thumb.className).toContain(spec.thumb);
    expect(thumb.className).toContain(spec.on);
    expect(thumb.className).not.toContain('aspect-square');
    expect(thumb.className).not.toMatch(/\btranslate-/);

    rerender(<SwitchTrack size={size} checked={false} />);
    const offThumb = (container.firstElementChild as HTMLElement).firstElementChild as HTMLElement;
    expect(offThumb.className).toContain('ml-0');
  });
});

describe('ToggleSwitch unification', () => {
  it('delegates default settings variant to Switch size="md"', () => {
    const onClick = vi.fn();
    const { rerender } = render(<ToggleSwitch enabled={false} onClick={onClick} label="Notifications" />);
    const control = screen.getByRole('switch', { name: 'Notifications' });
    const thumb = control.firstElementChild as HTMLElement;

    expect(control.getAttribute('aria-checked')).toBe('false');
    expect(control.className).toContain('h-5');
    expect(control.className).toContain('w-9');
    expect(control.className).toContain('items-center');
    expect(control.className).toContain('bg-border-strong');
    expect(thumb.className).toContain('size-4');
    expect(thumb.className).toContain('ml-0');
    expect(thumb.className).not.toContain('aspect-square');
    expect(thumb.className).not.toMatch(/\btranslate-/);

    fireEvent.click(control);
    expect(onClick).toHaveBeenCalledTimes(1);

    rerender(<ToggleSwitch enabled disabled onClick={onClick} label="Notifications" />);
    expect(control.getAttribute('aria-checked')).toBe('true');
    expect(control.className).toContain('bg-primary');
    expect(control.hasAttribute('disabled')).toBe(true);
    expect(thumb.className).toContain('ml-4');
  });

  it('preserves the onboarding variant class and role contract', () => {
    const onClick = vi.fn();
    render(<ToggleSwitch variant="onboarding" enabled onClick={onClick} label="Enable Codex" />);
    const control = screen.getByRole('switch', { name: 'Enable Codex' });
    expect(control.className).toBe('onboarding-enable-switch');
    expect(control.getAttribute('aria-checked')).toBe('true');
    fireEvent.click(control);
    expect(onClick).toHaveBeenCalledTimes(1);
  });
});
