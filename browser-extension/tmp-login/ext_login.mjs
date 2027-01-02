// The extension's own sign-in window at avibe.bot: which document it is, from the extension's own request to the press on
// "Connect". No import, no secret, no file, no output. Every error and every state is a fixed word; no address, account or
// token of a page is returned.
//
// The proof has two halves, and check() asks for both again each time:
// 1. WHERE IT CAME FROM. Chrome loads this window out of sight and shows it when its page is ready, so nobody can watch the
//    request. But the window's own history keeps, for its one entry, the address that was asked for (userTypedURL) beside the
//    address the redirect led to. The first has to be the extension's request, the second the page for exactly that request.
// 2. THAT IT IS STILL THE SAME. Each loaded document has one loaderId. history.replaceState keeps it, every load gives a new
//    one, a reload of the same address too.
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
  const opened = [];
  const note = (page) => opened.push(page);
  context.on('page', note);
  try {
    alive();
    await popup.getByRole('button', { name: 'Sign in to Avibe', exact: true }).click();
    for (const until = Date.now() + within; !opened.length; await pause(100)) {
      alive();
      if (Date.now() > until) fail('no_sign_in_window');
    }
    const [page] = opened;
    const own = new SignInWindow({ page, cdp: await context.newCDPSession(page), account, client, extensionId, alive });
    await own.take(0);
    if (opened.length !== 1) fail('two_windows');
    return { state: own.state, window: own };
  } finally {
    context.off('page', note);
  }
}

class SignInWindow {
  constructor(own) { Object.assign(this, own, { byPassword: false, pressed: false }); }

  /** The document that stands there, and the address that was asked for when the window came to it. */
  async now() {
    const { frameTree } = await this.cdp.send('Page.getFrameTree');
    if (frameTree.childFrames?.length) fail('frame_inside');
    const { currentIndex, entries } = await this.cdp.send('Page.getNavigationHistory');
    const url = frameTree.frame.url + (frameTree.frame.urlFragment ?? '');
    if (currentIndex !== entries.length - 1 || entries[currentIndex].url !== url) fail('history');
    return { loader: frameTree.frame.loaderId, url, step: currentIndex, came: entries[currentIndex].userTypedURL };
  }

  /** Takes the page the window has come to at step `step` of its history, if the extension's request led there. */
  async take(step) {
    await this.page.waitForLoadState('domcontentloaded', { timeout: 10_000 });
    const now = await this.now();
    if (now.step !== step) fail('another_load');
    const request = extensionRequest(at(now.came, this.account, AUTHORIZE), this);
    if (this.asked && !same(request, this.asked)) fail('another_request');
    this.asked = request;
    const state = new URL(now.url).pathname === CONSENT ? 'consent' : 'login';
    if (state === 'consent') consentAddress(now.url, this); else loginAddress(now.url, this);
    Object.assign(this, { loader: now.loader, came: now.came, state, step });
    return { state };
  }

  /** The same document, the same request, no other load: throws otherwise. Call it right before every use of the page. */
  async check() {
    this.alive();
    if (this.page.isClosed()) fail('window_closed');
    const now = await this.now();
    if (now.loader !== this.loader) fail('another_document');
    if (now.step !== this.step || now.came !== this.came) fail('another_load');
    if (this.state === 'consent') consentAddress(now.url, this); else loginAddress(now.url, this);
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
      if (this.page.isClosed()) return { state: 'closed', seconds: seconds() };
      const path = new URL(this.page.url()).pathname;
      if (path === CONSENT) {
        await this.take(this.step + 1);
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
      if (this.page.isClosed()) return { state: 'closed', seconds: seconds() };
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
    if (!this.page.isClosed()) await this.page.close();
    return { state: 'closed_by_hand' };
  }
}

function clock() {
  const began = performance.now();
  return () => Math.round((performance.now() - began) / 100) / 10;
}
