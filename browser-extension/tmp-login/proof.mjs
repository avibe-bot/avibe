// Tries ext_login.mjs with the real extension 1.0.1 in a real Chromium. First against the real sign-in page of avibe.bot, without
// an account: nothing is sent, "Sign in" is never pressed. Then the rest of the way against a stand-in on this machine.
import assert from 'node:assert/strict';
import { createHash, X509Certificate } from 'node:crypto';
import { mkdtempSync, readFileSync } from 'node:fs';
import { createServer } from 'node:https';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { chromium } from 'playwright';
import { openExtensionSignIn } from './ext_login.mjs';

const account = 'https://avibe.bot', client = 'avibe-chrome-extension', extensionId = 'badbncpidahpfhacoplbflhiagoknoem';
const extension = process.argv[2], tls = process.argv[3];
const popupURL = `chrome-extension://${extensionId}/popup.html`;
const results = [];
const row = async (name, run) => {
  const began = Date.now();
  try { const said = await run(); results.push([name, 'ok']); console.log('OK  ', name, '|', JSON.stringify(said ?? ''), '|', Date.now() - began, 'ms'); }
  catch (error) { results.push([name, 'RED']); console.log('RED ', name, '|', String(error.stack).split('\n').slice(0, 6).join(' / ')); }
};

async function launch(more = []) {
  const context = await chromium.launchPersistentContext(mkdtempSync(join(tmpdir(), 'login-proof-')), {
    channel: 'chromium', headless: false, locale: 'en-US', viewport: null,
    args: [`--disable-extensions-except=${extension}`, `--load-extension=${extension}`, '--password-store=basic', '--use-mock-keychain',
      '--disable-sync', '--disable-background-networking', '--no-proxy-server', '--window-size=1280,900', ...more],
  });
  context.setDefaultTimeout(5_000);
  const worker = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker', { timeout: 20_000 });
  assert.equal(new URL(worker.url()).hostname, extensionId);
  const openPopup = async () => {
    for (const page of context.pages()) if (page.url() === popupURL || page.url().startsWith(account)) await page.close();
    const background = context.serviceWorkers()[0] ?? await context.waitForEvent('serviceworker');
    const opened = context.waitForEvent('page', { predicate: (page) => page.url() === popupURL || page.url() === 'about:blank' });
    await background.evaluate((url) => chrome.windows.create({ url, type: 'popup', width: 400, height: 660 }), popupURL);
    const popup = await opened;
    await popup.waitForURL(popupURL);
    await popup.getByRole('button', { name: 'Sign in to Avibe', exact: true }).waitFor();
    return popup;
  };
  const begin = async () => {
    const popup = await openPopup();
    return { popup, ...await openExtensionSignIn({ context, popup, account, client, extensionId }) };
  };
  return { context, begin };
}
const refuses = async (promise, ...why) => { const error = await promise.then(() => null, (found) => found); assert.ok(error, 'it was not refused'); assert.ok(why.includes(error.message), error.message); return error.message; };

// ---------- the real page ----------
{
  const { context, begin } = await launch();
  console.log('Chromium', context.browser()?.version());
  const each = async (run) => { const own = await begin(); try { return await run(own); } finally { await own.window.close(); } };
  await row('real page: the same document from the request to the typed password', () => each(async ({ state, window }) => {
    assert.equal(state, 'login');
    const before = { loader: window.loader, keys: [...new URL(window.page.url()).searchParams.keys()] };
    await window.usePassword();
    await window.page.locator('form[method="dialog"] input[type="email"]').fill('nobody@example.invalid');
    await window.check();
    await window.page.locator('form[method="dialog"] input[type="password"]').fill('not-a-password');
    await window.check();
    const button = window.page.locator('form[method="dialog"] button[type="submit"]');
    assert.equal((await button.textContent()).trim(), 'Sign in');
    assert.equal(window.loader, before.loader);
    return { keysBefore: before.keys, keysAfter: [...new URL(window.page.url()).searchParams.keys()], step: window.step, windows: context.pages().length };
  }));
  await row('real page: closed by hand without a press, the extension says', async () => {
    const own = await begin();
    await own.window.close();
    await own.popup.waitForTimeout(1_500);
    return (await own.popup.locator('body').innerText()).split(/\n+/).slice(0, 8);
  });
  const mustRefuse = (name, change, ...why) => row(`real page, must be refused: ${name}`, () => each(async ({ window }) => {
    await window.usePassword();
    await change(window.page);
    return refuses(window.check(), ...why);
  }));
  await mustRefuse('reload', (page) => page.reload({ waitUntil: 'domcontentloaded' }), 'another_document');
  await mustRefuse('the same address loaded again', (page) => page.goto(page.url(), { waitUntil: 'domcontentloaded' }), 'another_document');
  await mustRefuse('another request in next', (page) => page.evaluate(() => { const url = new URL(location.href); url.searchParams.set('next', url.searchParams.get('next').replace(/state=.{5}/, 'state=AAAAA')); history.replaceState(null, '', url); }), 'next');
  await mustRefuse('one parameter more', (page) => page.evaluate(() => { const url = new URL(location.href); url.searchParams.set('continuation', 'x'); history.replaceState(null, '', url); }), 'parameter');
  await mustRefuse('a frame inside', (page) => page.evaluate(() => { document.body.append(document.createElement('iframe')); }), 'frame_inside');
  await row('real page, must be refused: the link followed before the page was ready', () => each(async ({ window }) => {
    const href = await window.page.getByRole('link', { name: 'Sign in with password', exact: true }).getAttribute('href');
    await window.page.goto(new URL(href, account).href, { waitUntil: 'domcontentloaded' });
    return refuses(window.usePassword(), 'another_document');
  }));
  await context.close();
}

// ---------- the stand-in ----------
const cert = readFileSync(join(tls, 'cert.pem'));
const email = 'person@example.test';
let signedIn = false, answer = 'close', passwords = [];
const html = (body) => `<!doctype html><html lang="en"><meta charset="utf-8"><title>stand-in</title><main>${body}</main></html>`;
const server = createServer({ cert, key: readFileSync(join(tls, 'key.pem')) }, (request, response) => {
  const url = new URL(request.url, account);
  const go = (to) => { response.writeHead(303, { Location: to, 'Cache-Control': 'no-store' }); response.end(); };
  const show = (body) => { response.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }); response.end(html(body)); };
  if (url.pathname === '/api/browser-extension/auth/authorize') return go(signedIn ? `/oauth/extension/consent${url.search}` : `/login?next=${encodeURIComponent(url.pathname + url.search)}`);
  if (url.pathname === '/login') return show(`<a href="#">Sign in with password</a><script>
    const a = document.querySelector('a'), next = new URL(location.href).searchParams.get('next');
    setTimeout(() => { a.__reactProps$x = {}; a.onclick = (event) => { event.preventDefault();
      history.replaceState(null, '', '/login?' + new URLSearchParams({ mode: 'signin', next, lang: 'en' }));
      const form = document.createElement('form'); form.method = 'dialog'; form.innerHTML = '<input type="email"><input type="password" autocomplete="current-password"><button type="submit">Sign in</button><p></p>';
      form.onsubmit = async (e) => { e.preventDefault(); const r = await fetch('/stand-in/sign-in', { method: 'POST', body: form[1].value }); if (r.ok) location.assign(next); else form.querySelector('p').textContent = 'Invalid email or password.'; };
      document.querySelector('main').append(form); }; }, 700);</script>`);
  if (url.pathname === '/stand-in/sign-in') { let body = ''; request.on('data', (part) => { body += part; }); request.on('end', () => { passwords.push(body); signedIn = body === 'right-password'; response.writeHead(signedIn ? 204 : 403); response.end(); }); return; }
  if (url.pathname === '/oauth/extension/consent') {
    const back = new URL(url.searchParams.get('redirect_uri'));
    // A wrong state on purpose: the extension throws the answer away and sends nothing further.
    back.search = new URLSearchParams({ code: 'A'.repeat(43), state: 'B'.repeat(43) });
    const press = answer === 'close' ? `location.href = ${JSON.stringify(back.href)}` : `location.href = location.pathname + location.search + '&again=1'`;
    return show(`<p>Signed in <strong title="${email}">${email.replace('@', '<wbr>@')}</strong></p>${url.searchParams.has('again') ? '<p role="alert">Not connected yet. Check the account above, then press Connect again.</p>' : ''}<button>Connect</button><script>document.querySelector('button').onclick = () => setTimeout(() => { ${press} }, 400);</script>`);
  }
  response.writeHead(404); response.end();
});
await new Promise((ready) => { server.listen(0, '127.0.0.1', ready); });
const spki = createHash('sha256').update(new X509Certificate(cert).publicKey.export({ type: 'spki', format: 'der' })).digest('base64');
{
  const { context, begin } = await launch([`--host-resolver-rules=MAP avibe.bot 127.0.0.1:${server.address().port}, MAP * ~NOTFOUND, EXCLUDE 127.0.0.1`, `--ignore-certificate-errors-spki-list=${spki}`]);
  const byPassword = async (window, password) => {
    await window.usePassword();
    await window.page.locator('input[type="email"]').fill(email);
    await window.page.locator('input[type="password"]').fill(password);
    await window.check();
    await window.page.getByRole('button', { name: 'Sign in', exact: true }).click();
    return window.afterPassword();
  };
  await row('stand-in: a wrong password is said, and nothing goes on', async () => {
    const { window } = await begin();
    const found = await byPassword(window, 'wrong-password');
    assert.equal(found.state, 'refused');
    await window.close();
    return found;
  });
  await row('stand-in: password, the page with the account, one press, the window closes by itself', async () => {
    const { window } = await begin();
    const signed = await byPassword(window, 'right-password');
    assert.equal(signed.state, 'consent');
    assert.equal(await window.names('somebody@else.test'), false);
    assert.equal(await window.names(email), true);
    const pressed = await window.connect(email);
    assert.equal(pressed.state, 'closed');
    await refuses(window.connect(email), 'pressed_before');
    return { signed, pressed };
  });
  await row('stand-in: signed in already, the page comes at once; another window in front for 20 s, then the press', async () => {
    const { popup, state, window } = await begin();
    assert.equal(state, 'consent');
    await popup.bringToFront();
    await popup.waitForTimeout(20_000);
    const pressed = await window.connect(email);
    assert.equal(pressed.state, 'closed');
    return pressed;
  });
  await row('stand-in: a press that connects nothing is told apart', async () => {
    answer = 'again';
    const { window } = await begin();
    const pressed = await window.connect(email, 3_000);
    assert.equal(pressed.state, 'open');
    assert.equal(pressed.said.length, 1);
    await window.close();
    return pressed;
  });
  await row('stand-in, must be refused: another account on the page', async () => {
    const { window } = await begin();
    const why = await refuses(window.connect('somebody@else.test'), 'another_account');
    await window.close();
    return why;
  });
  assert.deepEqual(passwords, ['wrong-password', 'right-password']);
  await context.close();
}
server.close();
const red = results.filter(([, how]) => how !== 'ok');
console.log(`${results.length} rows, ${red.length} red`);
process.exit(red.length ? 1 : 0);
