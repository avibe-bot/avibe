type PageRead = { code: 'ok'; text: string } | { code: 'user_turn' | 'result_too_large' };

// Chrome serializes this function into the isolated world of the approved tab.
// Keep field values inside that world and return only the redacted snapshot.
export function snapshotPage(maxBytes: number): { url: string; result: PageRead } {
  const url = location.href;
  const body = document.body;
  if (!body) return { url, result: { code: 'user_turn' } };
  const values = new Set<string>();
  const tokens = /(?:^|\s)(?:current-password|new-password|one-time-code|cc-[a-z-]+)(?:\s|$)/i;
  const knownNames = /\b(?:pass(?:word|code)|card\s*(?:number|no)|credit\s*card|cc\s*(?:number|num|no|csc|cvv|cvc)|cvv2?|cvc2?|csc|(?:card|security)\s*code|otp)\b/i;
  const uncertain = /\b(?:secret|credential|verification\s*(?:code|number)|authentication\s*code|payment\s*(?:details|number))\b/i;
  for (const field of body.querySelectorAll('input,textarea,select,[contenteditable],[role="textbox"]')) {
    if (field instanceof HTMLInputElement && field.type === 'hidden') continue;
    const attributes = ['id', 'name', 'placeholder', 'aria-label', 'title'].map((name) => field.getAttribute(name) ?? '');
    if (field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement) {
      attributes.push(...Array.from(field.labels ?? [], (label) => label.textContent ?? ''));
    }
    for (const id of (field.getAttribute('aria-labelledby') ?? '').split(/\s+/)) {
      if (id) attributes.push(document.getElementById(id)?.textContent ?? '');
    }
    const label = attributes.join(' ').replace(/([a-z])([A-Z])/g, '$1 $2').replace(/[_-]/g, ' ');
    const sensitive = field.getAttribute('type')?.toLowerCase() === 'password' ||
      tokens.test(field.getAttribute('autocomplete') ?? '') || knownNames.test(label);
    if (!sensitive && !uncertain.test(label)) continue;
    if (!sensitive || !(field instanceof HTMLInputElement || field instanceof HTMLTextAreaElement)) {
      return { url, result: { code: 'user_turn' } };
    }
    if (field.value) values.add(field.value);
    const supplied = field.getAttribute('value');
    if (supplied) values.add(supplied);
  }
  let text = body.innerText;
  if (text.length > maxBytes) return { url, result: { code: 'result_too_large' } };
  // Mask any visible echoes of recognized field values as well as the fields.
  const mask = '[masked]';
  for (const value of [...values].sort((a, b) => b.length - a.length)) {
    const expansion = mask.length - value.length;
    if (expansion > 0) {
      // Check expansion before building the replacement string in the tab.
      let length = text.length;
      for (let i = text.indexOf(value); i !== -1; i = text.indexOf(value, i + value.length)) {
        length += expansion;
        if (length > maxBytes) return { url, result: { code: 'result_too_large' } };
      }
    }
    text = text.replaceAll(value, mask);
  }
  return { url, result: { code: 'ok', text } };
}
