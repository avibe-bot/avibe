(() => {
  'use strict';
  if (window.top !== window || location.origin !== __AVIBE_MOBILE_ORIGIN__ || location.pathname !== '/mobile/mobile.html') return;
  const port = window.avibeMobilePort;
  if (!port || typeof port.postMessage !== 'function') return;
  const pending = new Map();
  let nextId = 0;
  port.onmessage = ({ data }) => {
    let reply;
    try { reply = JSON.parse(data); } catch { return; }
    const request = pending.get(reply?.id);
    if (!request) return;
    pending.delete(reply.id);
    if (request.timeout !== null) window.clearTimeout(request.timeout);
    if (reply.ok) request.resolve(reply.result);
    else request.reject(reply.error);
  };
  const call = (method, params = {}) => new Promise((resolve, reject) => {
    const id = String(++nextId);
    const request = JSON.stringify({ id, method, params });
    if (request.length > 4096) {
      reject({ code: 'invalid_argument', message: 'The request is too large.' });
      return;
    }
    // The native browser activity answers on return or cancellation.
    const timeout = method === 'app.openPage' ? null : window.setTimeout(() => {
      pending.delete(id);
      reject({
        code: params.attemptId ? 'result_uncertain' : 'network',
        message: 'The mobile account request timed out.',
      });
    }, 90000);
    pending.set(id, { resolve, reject, timeout });
    port.postMessage(request);
  });
  Object.defineProperty(window, 'avibeMobile', {
    value: Object.freeze({ contract: 1, platform: 'android', authResume: true, call }),
  });
})();
