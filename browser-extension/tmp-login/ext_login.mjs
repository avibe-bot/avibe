// The extension's own sign-in window at avibe.bot: which document it is, from the extension's own request to the press on
// "Connect". No import, no secret, no file, no output. Every error and every state is a fixed word; no address, account or
// token of a page is returned.
//
// The proof: Chrome gives each loaded document one loaderId. history.replaceState keeps it, every load gives a new one, a
// reload of the same address too. The window's main frame has loaded exactly the one redirect chain that began with the
// extension's request, so the document that stands there at its end belongs to that request. check() asks again each time.
const AUTHORIZE = '/api/browser-extension/auth/authorize';
const CONSENT = '/oauth/extension/consent';
const TOKEN = /^[A-Za-z0-9_-]{43}$/;
const REQUEST = ['client_id', 'code_challenge', 'code_challenge_method', 'redirect_uri', 'response_type', 'state'];
const SAID = {
  login: ['Invalid email or password.', "We couldn't finish signing you in. Try again."],
  consent: ['Not connected yet. Check the account above, then press Connect again.'],
};
const fail = (why) => { throw new Error(why); };
const pause = (ms) => new Promise((done) => { setTimeout(done, ms); });

function query(url) {
  const found = new Map();
  for (const [key, value] of url.searchParams) {
    if (found.has(key)) fail('parameter_twice');
    found.set(key, value);
  }
  return found;
}
const same = (a, b) => a.size === b.size && [...a].every(([key, value]) => b.get(key) === value);

/** The extension's request: its six parameters and no other, for this client and this extension. */
function extensionRequest(url, { client, extensionId }) {
  const q = query(url);
  if ([...q.keys()].sort().join() !== REQUEST.join() || q.get('client_id') !== client || q.get('response_type') !== 'code' ||
      q.get('code_challenge_method') !== 'S256' || !TOKEN.test(q.get('state')) || !TOKEN.test(q.get('code_challenge')) ||
      q.get('redirect_uri') !== `https://${extensionId}.chromiumapp.org/account`) fail('not_the_extensions_request');
  return q;
}

function at(raw, account, path) {
  const url = new URL(raw);
  if (url.origin !== account || url.pathname !== path || url.username || url.password || url.hash) fail('address');
  return url;
}

/** `next` is the extension's request and nothing else is asked. Before the change of mode: no mode or "magic", no language or "en".
 *  After it the page itself writes mode=signin and lang=en (loginModeHref in avibe.bot's login-mode.ts). */
function loginAddress(raw, { account, asked, byPassword }) {
  const q = query(at(raw, account, '/login'));
  const next = new URL(q.get('next') ?? fail('next'), account);
  if (!same(query(at(next.href, account, AUTHORIZE)), asked)) fail('next');
  const mode = q.get('mode');
  const lang = q.get('lang');
  for (const key of ['next', 'mode', 'lang']) q.delete(key);
  if (q.size) fail('parameter');
  if (byPassword ? mode !== 'signin' || lang !== 'en' : ![undefined, 'magic'].includes(mode) || ![undefined, 'en'].includes(lang)) fail('mode');
}

function consentAddress(raw, { account, asked }) {
  const q = query(at(raw, account, CONSENT));
  if (q.has('again') && q.get('again') !== '1') fail('parameter');
  q.delete('again');
  if (!same(q, asked)) fail('parameter');
}

/**
 * Presses "Sign in to Avibe" in the extension's window `popup` and waits for the window it opens.
 * `alive` is called before every step and throws when the work's time is over.
 * Returns { state: 'login' | 'consent', window }, or throws.
 */
export async function openExtensionSignIn({ context, popup, account, client, extensionId, alive = () => {}, within = 15_000 }) {
  const loads = [];
  const note = (request) => { if (request.isNavigationRequest()) loads.push(request); };
  const frameOf = (request) => { try { return request.frame(); } catch { return null; } };
  const first = () => loads.filter((request) => {
    if (request.redirectedFrom()) return false;
    try {
      const url = new URL(request.url());
      return url.origin === account && url.pathname === AUTHORIZE;
    } catch { return false; }
  });
  context.on('request', note);
  const forget = () => context.off('request', note);
  try {
    alive();
    await popup.getByRole('button', { name: 'Sign in to Avibe', exact: true }).click();
    let page;
    let chain;
    for (const until = Date.now() + within; ; await pause(100)) {
      alive();
      const asked = first();
      if (asked.length > 1) fail('two_requests');
      page = asked.length ? frameOf(asked[0])?.page() : undefined;
      if (page && page !== popup) {
        chain = [];
        for (let request = asked[0]; request; request = request.redirectedTo()) chain.push(request);
        const end = new URL(chain.at(-1).url()).pathname;
        if (chain.length > 1 && (end === '/login' || end === CONSENT) && page.url() === chain.at(-1).url()) break;
      }
      if (Date.now() > until) fail('no_sign_in_window');
    }
    const asked = extensionRequest(new URL(chain[0].url()), { client, extensionId });
    if (chain.length !== 2) fail('redirects');
    return await new SignInWindow({ page, cdp: await context.newCDPSession(page), loads, frameOf, forget, account, client, extensionId, asked, alive }).take(2);
  } catch (error) {
    forget();
    throw error;
  }
}

class SignInWindow {
  constructor(own) { Object.assign(this, own, { byPassword: false, pressed: false }); }

  /** Every document the window's main frame has asked for, redirects included. */
  asks() { return this.loads.filter((request) => this.frameOf(request) === this.page.mainFrame()); }

  async tree() {
    const { frameTree } = await this.cdp.send('Page.getFrameTree');
    if (frameTree.childFrames?.length) fail('frame_inside');
    return { loader: frameTree.frame.loaderId, url: frameTree.frame.url + (frameTree.frame.urlFragment ?? '') };
  }

  /** Takes the document that stands at the end of a chain already looked at; `expected` loads and no other led to it. */
  async take(expected) {
    await this.page.waitForLoadState('domcontentloaded', { timeout: 10_000 });
    const { loader, url } = await this.tree();
    const state = new URL(url).pathname === CONSENT ? 'consent' : 'login';
    if (state === 'consent') consentAddress(url, this); else loginAddress(url, this);
    if (this.asks().length !== expected) fail('another_load');
    Object.assign(this, { loader, state, expected });
    return { state, window: this };
  }

  /** The same document, the same request, no other load: throws otherwise. Call it right before every use of the page. */
  async check() {
    this.alive();
    if (this.page.isClosed()) fail('window_closed');
    const { loader, url } = await this.tree();
    if (loader !== this.loader) fail('another_document');
    if (this.state === 'consent') consentAddress(url, this); else loginAddress(url, this);
    if (this.asks().length !== this.expected) fail('another_load');
    return { state: this.state };
  }

  /** "Sign in with password". Before the page's own script has taken the link over it is an ordinary link and would load
   *  another document, so the press waits for that. */
  async usePassword() {
    if (this.state !== 'login' || this.byPassword) fail('not_now');
    await this.check();
    const link = this.page.getByRole('link', { name: 'Sign in with password', exact: true });
    await link.waitFor({ state: 'visible', timeout: 10_000 });
    const taken = () => link.evaluate((element) => Object.keys(element).some((key) => key.startsWith('__reactProps$')));
    for (const until = Date.now() + 10_000; !await taken(); await pause(100)) {
      this.alive();
      if (Date.now() > until) fail('page_not_ready');
    }
    await link.click();
    await this.page.locator('form[method="dialog"] input[type="password"][autocomplete="current-password"]').waitFor({ state: 'visible', timeout: 5_000 });
    this.byPassword = true;
    await this.check();
    return { state: 'password_form' };
  }

  /** After "Sign in" was pressed. Follows only the page's own way: the extension's request once more, and from there the consent page. */
  async afterPassword(within = 20_000) {
    if (this.state !== 'login' || !this.byPassword) fail('not_now');
    const seconds = clock();
    while (seconds() * 1000 < within) {
      this.alive();
      if (this.page.isClosed()) {
        this.forget();
        return { state: 'closed', seconds: seconds() };
      }
      const path = new URL(this.page.url()).pathname;
      if (path === CONSENT) {
        const chain = this.asks().slice(this.expected);
        if (chain.length !== 2 || chain[1].redirectedFrom() !== chain[0]) fail('redirects');
        if (!same(extensionRequest(at(chain[0].url(), this.account, AUTHORIZE), this), this.asked)) fail('another_request');
        await this.take(this.expected + 2);
        return { state: 'consent', seconds: seconds() };
      }
      if (path !== '/login' && path !== AUTHORIZE) return { state: 'elsewhere', seconds: seconds() };
      if (path === '/login') for (const said of SAID.login) if (await this.shows(said)) return { state: 'refused', said, seconds: seconds() };
      await pause(150);
    }
    return { state: 'nothing_happened', seconds: seconds() };
  }

  async shows(text) { return this.page.getByText(text, { exact: true }).isVisible().catch(() => false); }

  /** Whether the consent page names exactly this account. */
  async names(email) {
    if (this.state !== 'consent') fail('not_now');
    await this.check();
    const shown = this.page.locator('main strong[title]');
    return await shown.count() === 1 && await shown.getAttribute('title') === email && await shown.textContent() === email;
  }

  /** The ONE press on "Connect". Afterwards nothing is touched: how long until the window has closed by itself, or what stands there. */
  async connect(email, within = 20_000) {
    if (this.pressed) fail('pressed_before');
    if (!await this.names(email)) fail('another_account');
    const button = this.page.getByRole('button', { name: 'Connect', exact: true });
    if (await button.count() !== 1 || !await button.isEnabled()) fail('no_button');
    await this.check();
    this.pressed = true;
    const seconds = clock();
    await button.click({ noWaitAfter: true, timeout: 3_000 }).catch((error) => { if (!this.page.isClosed()) throw error; });
    while (seconds() * 1000 < within) {
      this.alive();
      if (this.page.isClosed()) {
        this.forget();
        return { state: 'closed', seconds: seconds() };
      }
      await pause(50);
    }
    const url = new URL(this.page.url());
    const known = { [this.account]: 'avibe.bot', [`https://${this.extensionId}.chromiumapp.org`]: 'the_extensions_address' };
    const said = [];
    for (const text of SAID.consent) if (await this.shows(text)) said.push(text);
    const path = [CONSENT, '/login', '/account', '/auth/unavailable'].includes(url.pathname) ? url.pathname : 'another';
    return { state: 'open', seconds: seconds(), origin: known[url.origin] ?? 'another', path, said };
  }

  /** Closes the window by hand, without a press. */
  async close() {
    this.forget();
    if (!this.page.isClosed()) await this.page.close();
    return { state: 'closed_by_hand' };
  }
}

function clock() {
  const began = performance.now();
  return () => Math.round((performance.now() - began) / 100) / 10;
}
