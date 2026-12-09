import { StrictMode, useRef } from 'react';
import { createRoot } from 'react-dom/client';
import { Markdown } from '../../src/components/ui/markdown';
import { SelectionQuoteToolbar } from '../../src/components/workbench/SelectionQuoteToolbar';
import '../../src/i18n';
import '../../src/index.css';

// Two transcript bubbles rendered by the production Markdown renderer under the
// production selection toolbar, with a timestamp between them that is not
// Markdown. What this fixture exists to check is the Range a real browser makes
// for a double-click, a triple-click, or a drag, which jsdom cannot produce.
const BUBBLES = [
  [
    'Before **bold words** after.',
    '',
    'Second paragraph with `code`.',
    '',
    '- first item',
    '- second item',
  ].join('\n'),
  '前面 **加粗文字** 后面',
];

export function Fixture() {
  const containerRef = useRef<HTMLDivElement>(null);
  return (
    <div ref={containerRef} className="min-h-dvh space-y-4 bg-background p-4 text-[15px] text-foreground">
      <div className="max-w-xl rounded-2xl border border-border bg-surface p-3">
        <Markdown content={BUBBLES[0]} />
      </div>
      <span className="text-muted">12:00</span>
      <div className="max-w-xl rounded-2xl border border-border bg-surface p-3">
        <Markdown content={BUBBLES[1]} />
      </div>
      <pre data-testid="selection-code" className="max-w-xl rounded-xl border border-border bg-surface-2 p-3 font-mono text-xs text-foreground">
        <code>const token = 'emerald';</code>
      </pre>
      <textarea
        data-testid="selection-input"
        aria-label="Draft input"
        defaultValue="Draft text for selection"
        className="w-full max-w-xl rounded-xl border border-border bg-surface p-2 text-foreground"
      />
      <div className="relative h-8 max-w-xl">
        <div className="vr-pdf-text" style={{ ['--total-scale-factor' as string]: '1' }}>
          <span data-testid="selection-pdf-span" style={{ ['--font-height' as string]: '14px' }}>PDF layer text</span>
        </div>
      </div>
      <SelectionQuoteToolbar containerRef={containerRef} onQuote={() => undefined} />
    </div>
  );
}

createRoot(document.getElementById('root')!).render(<StrictMode><Fixture /></StrictMode>);
