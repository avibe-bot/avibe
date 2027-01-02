(() => {
  'use strict';
  if (window.top !== window || location.origin !== __AVIBE_ORIGIN__) return;
  const port = window.avibeNativePort;
  if (!port || typeof port.postMessage !== 'function') return;

  const metadata = __AVIBE_METADATA__;
  const documentKey = __AVIBE_DOCUMENT__;
  const pending = new Map();
  const listeners = new Map();
  let nextId = 0;
  let deliveredTap;

  port.onmessage = ({ data }) => {
    let reply;
    try {
      reply = JSON.parse(data);
    } catch {
      return;
    }
    if (reply === null || typeof reply !== 'object') return;
    if (typeof reply.event === 'string') {
      const handlers = listeners.get(reply.event);
      const tap = reply.event === 'push.opened' && metadata.capabilities.push >= 2 ? reply.payload : null;
      if (tap && (typeof tap.id !== 'string' || !tap.id || typeof tap.url !== 'string' || tap.id === deliveredTap)) return;
      let delivered = false;
      if (handlers) {
        for (const handler of [...handlers]) {
          if (handlers.has(handler)) {
            try {
              handler(reply.payload);
              delivered = true;
            } catch {
              console.error('An Avibe native event handler failed.');
            }
          }
        }
      }
      if (tap && delivered) {
        deliveredTap = tap.id;
        void call('push.openedAck', { id: tap.id }).catch(() => { if (deliveredTap === tap.id) deliveredTap = undefined; });
      }
      return;
    }
    const request = pending.get(reply.id);
    if (!request) return;
    pending.delete(reply.id);
    window.clearTimeout(request.timeout);
    if (reply.ok === true) request.resolve(reply.result);
    else request.reject(reply.error);
  };

  function call(method, params = {}) {
    return new Promise((resolve, reject) => {
      const id = String(++nextId);
      let data;
      try {
        data = JSON.stringify(documentKey ? { id, method, params, document: documentKey } : { id, method, params });
      } catch {
        reject({ code: 'invalid_request', message: 'Unable to encode native request.' });
        return;
      }
      const timeout = window.setTimeout(() => {
        pending.delete(id);
        reject({ code: 'unavailable', message: 'The native app did not answer.' });
      }, 10000);
      pending.set(id, { resolve, reject, timeout });
      try {
        port.postMessage(data);
      } catch {
        pending.delete(id);
        window.clearTimeout(timeout);
        reject({ code: 'unavailable', message: 'The native app is unavailable.' });
      }
    });
  }

  function on(event, handler) {
    let handlers = listeners.get(event);
    const first = !handlers;
    if (!handlers) {
      handlers = new Set();
      listeners.set(event, handlers);
    }
    handlers.add(handler);
    if (first && event === 'push.opened' && metadata.capabilities.push >= 2) {
      // Older Workbench bundles only install the event handler.
      void call('push.openedReady').catch(() => {});
    }
    if (first && event === 'android.workbenchRouteReady') {
      // The route can be ready before page code mounts the Workbench listener.
      // Refresh this document's subscription after the handler is in place.
      register();
    }
    return () => {
      handlers.delete(handler);
      if (handlers.size === 0 && listeners.get(event) === handlers) listeners.delete(event);
    };
  }

  Object.freeze(metadata.capabilities);
  Object.defineProperty(window, documentKey ? 'avibeAndroidVoice' : 'avibeNative', {
    value: Object.freeze({ ...metadata, call, on }),
    configurable: Boolean(documentKey),
  });
  // Each document gets its own reply proxy. Re-register after a history restore.
  function register() {
    port.postMessage(JSON.stringify(documentKey ? { subscribe: true, document: documentKey } : { subscribe: true }));
  }
  if (documentKey) {
    register();
    window.dispatchEvent(new Event('avibe:android-compat-bridge-ready'));
  } else {
    window.addEventListener('pageshow', register);
  }
})();
