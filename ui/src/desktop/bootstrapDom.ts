/**
 * Shipped DOM markup, binding, and state application for the Desktop App
 * bootstrap card. Consumed by both `desktop/src/main.ts` and the design frames
 * (`ui/design/frames/desktop/bootstrap.design.tsx`) so the bundled bootstrap
 * page and its design captures render the exact same markup and styles.
 */
import type { BootstrapCardView, BootstrapCatalog } from './bootstrapView';

export interface BootstrapCardElements {
  phaseTarget: HTMLElement;
  messageEl: HTMLElement;
  originRowEl: HTMLElement;
  originEl: HTMLElement;
  trackEl: HTMLElement;
  actionsEl: HTMLElement;
  hintEl: HTMLElement;
  retryEl: HTMLButtonElement;
  helpEl: HTMLButtonElement;
}

function escapeAttr(value: string): string {
  return value.replaceAll('&', '&amp;').replaceAll('"', '&quot;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
}

export function bootstrapCardMarkup(markSrc: string): string {
  return `<main class="desktop-bootstrap" role="main">
      <section class="desktop-bootstrap__card" aria-labelledby="title">
        <!--
          The product mark, reused from the application icon set so the bootstrap
          window and the Dock icon can never show two different logos.
        -->
        <img class="desktop-bootstrap__mark" src="${escapeAttr(markSrc)}" alt="" width="56" height="56" />

        <h1 class="desktop-bootstrap__title" id="title">Avibe</h1>

        <p class="desktop-bootstrap__message" id="message" role="status" aria-live="polite"></p>

        <p class="desktop-bootstrap__hint" id="hint" aria-live="polite" hidden></p>

        <div class="desktop-bootstrap__track" id="track" aria-hidden="true"><span class="desktop-bootstrap__bar"></span></div>

        <p class="desktop-bootstrap__origin" id="origin-row" hidden><code id="origin"></code></p>

        <div class="desktop-bootstrap__actions" id="actions" hidden>
          <button class="desktop-bootstrap__retry" id="retry" type="button"></button>
          <button class="desktop-bootstrap__help" id="help" type="button"></button>
        </div>
      </section>
    </main>`;
}

function requireChild<T extends HTMLElement = HTMLElement>(root: ParentNode, id: string): T {
  const element = root.querySelector<T>(`#${id}`);
  if (!element) {
    throw new Error(`bootstrap markup is missing #${id}`);
  }
  return element;
}

export function bindBootstrapCard(root: ParentNode, phaseTarget: HTMLElement): BootstrapCardElements {
  return {
    phaseTarget,
    messageEl: requireChild(root, 'message'),
    originRowEl: requireChild(root, 'origin-row'),
    originEl: requireChild(root, 'origin'),
    trackEl: requireChild(root, 'track'),
    actionsEl: requireChild(root, 'actions'),
    hintEl: requireChild(root, 'hint'),
    retryEl: requireChild<HTMLButtonElement>(root, 'retry'),
    helpEl: requireChild<HTMLButtonElement>(root, 'help'),
  };
}

export function mountBootstrapCard(container: HTMLElement, markSrc: string): BootstrapCardElements {
  container.innerHTML = bootstrapCardMarkup(markSrc);
  const stage = container.firstElementChild;
  if (!(stage instanceof HTMLElement)) {
    throw new Error('bootstrap markup did not produce a root stage element');
  }
  return bindBootstrapCard(stage, stage);
}

function renderPartsInto(target: HTMLElement, parts: readonly BootstrapCardView['messageParts'][number][]): void {
  const doc = target.ownerDocument;
  target.replaceChildren();
  for (const part of parts) {
    if (part.kind === 'mail') {
      const link = doc.createElement('a');
      link.className = 'desktop-bootstrap__mail';
      link.href = `mailto:${part.email}`;
      link.textContent = part.email;
      target.appendChild(link);
    } else if (part.kind === 'command') {
      const command = doc.createElement('span');
      command.className = 'desktop-bootstrap__command';
      command.textContent = part.text;
      target.appendChild(command);
    } else if (part.kind === 'nowrap') {
      const nowrap = doc.createElement('span');
      nowrap.className = 'desktop-bootstrap__nowrap';
      nowrap.textContent = part.text;
      target.appendChild(nowrap);
    } else if (part.text.length > 0) {
      target.appendChild(doc.createTextNode(part.text));
    }
  }
}

export function applyBootstrapCardView(
  elements: BootstrapCardElements,
  view: BootstrapCardView,
  catalog: BootstrapCatalog,
): void {
  elements.phaseTarget.dataset.phase = view.phase;
  renderPartsInto(elements.messageEl, view.messageParts);
  renderPartsInto(elements.hintEl, view.hintParts);
  elements.hintEl.hidden = !view.showHint;
  elements.trackEl.hidden = !view.showTrack;
  elements.originEl.textContent = view.origin ?? '';
  elements.originRowEl.hidden = view.origin === null;
  elements.retryEl.textContent = catalog.retry;
  elements.retryEl.hidden = !view.showRetry;
  elements.helpEl.textContent = catalog.installationHelp;
  elements.helpEl.hidden = !view.showHelp;
  elements.actionsEl.hidden = !view.showActions;
}
