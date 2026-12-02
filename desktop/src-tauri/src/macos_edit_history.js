(redo) => {
  // The element that holds focus, followed into same-origin frames and open
  // shadow roots. A cross-origin frame keeps its own focus out of reach: the
  // press then goes to its element here, which leaves it to the system's action.
  let target = document.activeElement;
  for (;;) {
    let inner = null;
    try {
      if (target && target.shadowRoot && target.shadowRoot.activeElement) {
        inner = target.shadowRoot.activeElement;
      } else if (target && target.contentDocument) {
        inner = target.contentDocument.activeElement;
      }
    } catch (_) {
      inner = null;
    }
    if (!inner || inner === target) break;
    target = inner;
  }
  target = target || document.body || document.documentElement;
  const view = (target.ownerDocument && target.ownerDocument.defaultView) || window;
  const press = new view.KeyboardEvent('keydown', {
    key: redo ? 'Z' : 'z',
    code: 'KeyZ',
    keyCode: 90,
    which: 90,
    metaKey: true,
    shiftKey: redo,
    bubbles: true,
    cancelable: true,
    composed: true,
  });
  return !target.dispatchEvent(press);
}
