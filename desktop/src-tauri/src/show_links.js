// Installed only by the desktop shell. Browser/iOS documents keep their own links.
(() => {
  if (window.self !== window.top) return;
  const apple = /Mac|iPhone|iPad|iPod/.test(navigator.platform);
  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0) return;
    // Match appLaunchIntent's tab modifier; macOS Ctrl-click belongs to its menu.
    if ((apple ? event.metaKey && !event.ctrlKey : event.ctrlKey && !event.metaKey)
        || (apple && event.ctrlKey) || event.altKey || event.shiftKey) return;
    const anchor = event.composedPath().find((node) => node instanceof HTMLAnchorElement);
    if (!anchor || anchor.hasAttribute('download')) return;
    let url;
    try { url = new URL(anchor.href); } catch { return; }
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password
        || !/^\/(show|p)\/[^/]+\//.test(url.pathname)) return;
    // This is a request, not an origin grant. Native code resolves membership
    // against the current Runtime and sends unknown destinations to the browser.
    event.preventDefault();
    const request = document.createElement('a');
    request.href = `avibe-app://show-link?url=${encodeURIComponent(url.href)}&id=${crypto.randomUUID()}`;
    document.body.append(request);
    try { request.click(); } finally { request.remove(); }
  });
})();
