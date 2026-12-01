import assert from 'node:assert/strict';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import test from 'node:test';
// The shared UI already owns jsdom; desktop CI installs its test dependencies.
const { JSDOM } = createRequire(new URL('../../ui/package.json', import.meta.url))('jsdom');
const script = fs.readFileSync(new URL('../src-tauri/src/show_links.js', import.meta.url), 'utf8');

function fixture(platform = 'MacIntel') {
  const dom = new JSDOM('<body></body>', { url: 'https://fixture.example/', runScripts: 'outside-only' });
  const { window } = dom;
  Object.defineProperty(window.navigator, 'platform', { value: platform });
  const requests = [];
  const ordinary = [];
  window.document.addEventListener('click', (event) => {
    const a = event.target.closest('a');
    if (a?.href.startsWith('avibe-app:')) { requests.push(a.href); event.preventDefault(); }
  });
  window.eval(script);
  window.document.addEventListener('click', (event) => {
    const a = event.target.closest('a');
    if (a && !event.defaultPrevented) ordinary.push(a.href);
    event.preventDefault(); // No real navigation or browser in this test.
  });
  return {
    requests, ordinary,
    click(href, modifiers = {}, download = false) {
      window.document.body.innerHTML = `<a target="_blank"><span>Show</span></a>`;
      const a = window.document.querySelector('a');
      a.href = href;
      if (download) a.setAttribute('download', '');
      a.firstChild.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true, button: 0, ...modifiers }));
    },
    close: () => window.close(),
  };
}

test('ordinary Show anchors preserve their complete destination through native intent', () => {
  const f = fixture();
  for (const href of ['https://fixture.example/show/ses-one/wake-routing?q=2#faces', 'https://fixture.example/p/share-one/chapter?mode=full#faces']) {
    f.click(href);
    const request = new URL(f.requests.at(-1));
    assert.equal(request.host, 'show-link');
    assert.equal(request.searchParams.get('url'), href);
    assert.ok(request.searchParams.get('id'));
  }
  assert.equal(f.ordinary.length, 0);
  f.close();
});

test('platform browser gestures, macOS context click, downloads and non-Show links keep default behavior', () => {
  for (const [platform, modifiers] of [['MacIntel', { metaKey: true }], ['MacIntel', { ctrlKey: true }], ['Win32', { ctrlKey: true }], ['Win32', { shiftKey: true }], ['MacIntel', { altKey: true }], ['MacIntel', { button: 1 }]]) {
    const f = fixture(platform);
    f.click('https://fixture.example/show/ses-one/', modifiers);
    assert.equal(f.requests.length, 0);
    assert.equal(f.ordinary.length, 1);
    f.close();
  }
  const f = fixture();
  for (const href of ['https://github.com/avibe-bot/avibe', 'https://fixture.example/settings', 'https://fixture.example/api/show-pages/ses-one', 'mailto:test@example.com']) f.click(href);
  f.click('https://fixture.example/show/ses-one/', {}, true);
  f.click('https://fixture.example/show/ses-one/?q=' + 'a'.repeat(32768));
  assert.equal(f.requests.length, 0);
  assert.equal(f.ordinary.length, 6);
  f.close();
});
