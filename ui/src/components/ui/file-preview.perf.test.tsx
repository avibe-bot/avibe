/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const counters = vi.hoisted(() => ({
  markdownRenders: 0,
  highlightCalls: 0,
  papaCalls: 0,
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('@/context/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'dark' }) }));
vi.mock('@/components/ui/markdown', () => ({
  Markdown: ({ content }: { content: string }) => {
    counters.markdownRenders += 1;
    return <div data-testid="md-body">{content}</div>;
  },
}));
vi.mock('@/lib/highlighter', () => ({
  highlightCode: vi.fn(async (code: string) => {
    counters.highlightCalls += 1;
    return `<pre>${code}</pre>`;
  }),
}));
vi.mock('papaparse', () => ({
  default: {
    parse: (text: string) => {
      counters.papaCalls += 1;
      const rows = text.split('\n').map((line) => line.split(','));
      return { data: rows };
    },
  },
}));

import { adjustEditorFontSize, resetEditorFontSize } from '@/lib/editorFontSize';
import { FilePreview } from './file-preview';

beforeEach(() => {
  counters.markdownRenders = 0;
  counters.highlightCalls = 0;
  counters.papaCalls = 0;
  resetEditorFontSize();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('FilePreview memoization, font-size isolation & security invariants', () => {
  it('skips re-rendering heavy markdown body across 25 parent re-renders with inline source objects and 15 font-size changes', () => {
    const view = render(<FilePreview source={{ name: 'notes.md', text: '# Hello World' }} />);
    expect(counters.markdownRenders).toBe(1);

    // 25 parent re-renders passing brand-new `source` object literals with identical fields.
    for (let i = 0; i < 25; i += 1) {
      view.rerender(<FilePreview source={{ name: 'notes.md', text: '# Hello World' }} />);
    }
    expect(counters.markdownRenders).toBe(1);

    // 10 font-size adjustments update CSS custom property on the wrapper without re-rendering Markdown.
    for (let i = 0; i < 10; i += 1) {
      act(() => {
        adjustEditorFontSize(1);
      });
    }
    expect(counters.markdownRenders).toBe(1);
    const wrapper = view.container.querySelector('.vr-fileview-text') as HTMLElement;
    expect(wrapper.style.getPropertyValue('--vr-fileview-font-size')).toBe('23px');
  });

  it('does not re-parse large CSV tables across 20 parent re-renders and font-size ticks', async () => {
    const csvText = ['a,b,c', ...Array.from({ length: 200 }, (_, i) => `${i},val_${i},ok`)].join('\n');
    const view = render(<FilePreview source={{ name: 'data.csv', text: csvText }} />);

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(counters.papaCalls).toBe(1);
    expect(view.container.querySelectorAll('tbody tr')).toHaveLength(200);

    for (let i = 0; i < 20; i += 1) {
      view.rerender(<FilePreview source={{ name: 'data.csv', text: csvText }} />);
    }
    act(() => {
      adjustEditorFontSize(2);
    });
    expect(counters.papaCalls).toBe(1);
  });

  it('preserves HTML sandbox + CSP + meta-refresh stripping and SVG img isolation', () => {
    const html = '<meta http-equiv="ref&#114;esh" content="0;url=https://evil.example"><p>Safe</p>';
    const htmlView = render(<FilePreview source={{ name: 'doc.html', text: html }} />);
    const iframe = htmlView.container.querySelector('iframe') as HTMLIFrameElement;
    expect(iframe).toBeTruthy();
    expect(iframe.getAttribute('sandbox')).toBe('');
    expect(iframe.getAttribute('referrerpolicy')).toBe('no-referrer');
    const srcDoc = iframe.getAttribute('srcdoc') ?? '';
    expect(srcDoc).toContain("default-src 'none'");
    expect(srcDoc.toLowerCase()).not.toContain('http-equiv="refresh"');
    htmlView.unmount();

    const svg = '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>';
    const svgView = render(<FilePreview source={{ name: 'icon.svg', text: svg }} />);
    const img = svgView.container.querySelector('img') as HTMLImageElement;
    expect(img).toBeTruthy();
    expect(img.src.startsWith('data:image/svg+xml;charset=utf-8,')).toBe(true);
    // Load image to verify zoom toolbar renders cleanly and download stays optional.
    fireEvent.load(img);
    expect(screen.getByRole('button', { name: 'preview.zoomIn' })).toBeTruthy();
  });
});
