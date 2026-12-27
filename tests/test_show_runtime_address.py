"""Show Page runtime address filter, observed at the HTTP transport."""
from unittest.mock import AsyncMock
from urllib.parse import quote

import httpx
import pytest

from config import paths
from core import show_runtime
from tests.test_ui_show_pages import _active_org_cookie, _create_show_page
from tests.ui_server_test_helpers import _remote_peer, _save_config, csrf_headers
from vibe import remote_access, ui_server


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv('AVIBE_HOME', str(tmp_path))
    config = _save_config(tmp_path)
    share = _create_show_page('ses123', 'public')
    manager = show_runtime.ShowRuntimeManager(offline=True, auto_install=False)
    manager._base_url = 'http://127.0.0.1:43210'
    monkeypatch.setattr(manager, '_negotiate_context_key_capability', AsyncMock())
    monkeypatch.setattr(manager, 'supports_render_markdown', AsyncMock(return_value=True))
    monkeypatch.setattr(show_runtime, 'get_show_runtime_manager', lambda: manager)
    seen = []

    async def record(self, request):
        seen.append((request.method, request.url.raw_path.decode(), request.headers.get('X-Vibe-Show-Target')))
        return httpx.Response(200, text='ok', headers={'content-type': 'text/markdown'})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', record)
    return config, share, seen


@pytest.mark.parametrize('surface', ['shared', 'editor', 'local'])
def test_show_runtime_address_filter(runtime, surface):
    config, share, seen = runtime
    client = ui_server.app.test_client()
    base = f'/p/{share}/' if surface == 'shared' else '/show/ses123/'
    kwargs = {'base_url': 'http://127.0.0.1:5123'}
    if surface != 'local':
        kwargs = {'base_url': 'https://alex.avibe.bot', 'environ_base': _remote_peer()}
    if surface == 'editor':
        client.set_cookie(remote_access.SESSION_COOKIE_NAME, _active_org_cookie(config), domain='alex.avibe.bot')
    page = paths.get_show_page_dir('ses123')
    name = '图片 [1].png'
    (page / name).write_bytes(b'picture')
    (page / '.notes').write_text('notes')
    for path in ('@id/@scope/module%2Bextra', '@id/__x00__virtual:avibe-show-hmr-transition-client',
                 '@id/__x00__vite/wasm-helper.js', '@id/__x00__vite/dynamic-import-helper.js',
                 'src/main.tsx?import&t=1780732068677', 'index.html?html-proxy&index=0.js',
                 'node_modules/.vite/deps/react.js?v=1a2b3c4d', 'src/missing.tsx?import',
                 'app.js?worker_file&type=module', 'app.js?raw', 'app.js?url', quote(name),
                 'api/item?tag=%5Bblue%5D&tag=green'):
        assert client.get(base + path, headers={'accept': 'text/javascript', 'sec-fetch-dest': 'script'}, **kwargs).status_code == 200, path
        assert seen.pop() == ('GET', '/sessions/ses123/app/' + path, None)
    for sent, forwarded in (
        ('a.png?v=3-zh', 'a.png'), ('data.json?_=1766770000000', 'data.json'),
        ('app.js?v=1.2.3', 'app.js'), ('style.css?v=1.2.3', 'style.css'),
        ('a.png?import&x', 'a.png?import'), ('style.css?direct&v=1.2.3', 'style.css?direct'),
        ('app.js?import&v=a&v=b&t=1780732068677', 'app.js?import&t=1780732068677'),
        ('app.js?worker_file&type=demo&url', 'app.js?url'),
        ('index.html?html-proxy&index=1.js&tab=2', 'index.html?html-proxy&index=1.js'),
    ):
        (page / sent.partition('?')[0]).touch()
        headers = {'accept': 'text/javascript', 'sec-fetch-dest': 'script'}
        assert client.get(base + sent, headers=headers, **kwargs).status_code == 200
        assert seen.pop() == ('GET', '/sessions/ses123/app/' + forwarded, None)
        assert client.get(base + 'absent/' + sent, headers=headers, **kwargs).status_code == 200
        assert seen.pop() == ('GET', '/sessions/ses123/app/absent/' + forwarded.partition('?')[0], None)
    fetch = {'accept': '*/*', 'sec-fetch-mode': 'cors', 'sec-fetch-dest': 'empty'}
    for route in ('point?form=b', 'point/?import&form=b', 'point?raw=1', 'point?import&import',
                  'point?worker_file&type=demo', 'point?v=%255b', 'point?t=1', 'point?inline&inline',
                  quote('价格/über uns') + '?raw', quote('e\u0301 ½'), 'ab/' * 170 + 'cd?form=b'):
        assert client.get(base + route, headers=fetch, **kwargs).status_code == 200, route
        assert seen.pop() == ('GET', '/sessions/ses123/app/' + route.partition('?')[0], None)
    external = page.parent / 'second picture.png'
    external.touch()
    assert client.get(base + '@fs' + quote(external.as_posix()), **kwargs).status_code == 404
    assert client.get(base + '@fs' + quote((page / name).as_posix()), **kwargs).status_code == 200
    assert seen.pop()[1].endswith(quote(name))
    (page / 'docs').mkdir()
    (page / 'docs/index.html').touch()
    for path in ('docs', 'docs/'):
        assert client.get(base + path + '?tab=2', headers={'accept': 'text/html'}, **kwargs).status_code == 200
        assert seen.pop() == ('GET', '/sessions/ses123/app/' + path, None)
    for path in ('?tab=2', 'reports/daily?tab=2'):
        assert client.get(base + path, headers={'accept': 'text/html'}, **kwargs).status_code == 200
        assert seen.pop() == ('GET', '/sessions/ses123/app/', None)
    assert client.get(base + 'reports?tab=2', headers={'accept': 'text/markdown'}, **kwargs).status_code == 200
    assert seen.pop() == ('GET', '/sessions/ses123/render-markdown', '/reports?tab=2')
    for path in ('@id/item[1]', '@id/item%60', '@id/item%255b', '__open-in-editor', '@fs/item.js?demo', '@id/item%252525255D',
                 '@id/' + 'a' * 513, 'item%60?import', 'item[1].js', 'item%5Cpath.js',
                 '@id/item?demo', '__vite-ping?demo', '__x00__item?demo', 'ab/' * 170 + 'cde?demo',
                 quote('a\u200bb'), quote('a\u00a0b'), quote('价格[1]'), '@fs/' + quote('价格'), 'item%25?demo',
                 '.notes?raw', '.notes?url', 'api%25252Fitem?tab=2', 'item%2500.js', 'item%255cfile.js',
                 'src//item[1].js', 'item%25255B.js'):
        assert client.get(base + path, headers={'accept': 'text/javascript', 'sec-fetch-dest': 'script'}, **kwargs).status_code == 404, path
    assert client.get(base + '@id/item%60', headers={'accept': 'text/html'}, **kwargs).status_code == 404
    assert client.request('HEAD', base + 'point?form=b', headers=fetch, **kwargs).status_code == 200
    assert seen.pop() == ('HEAD', '/sessions/ses123/app/point', None)
    assert client.get(base + 'docs%2525252525255b', headers={'accept': 'text/markdown'}, **kwargs).status_code == 404
    assert not seen


def test_show_runtime_address_not_found(runtime, monkeypatch):
    _, share, seen = runtime
    client = ui_server.app.test_client()
    client._client.headers.pop('accept', None)  # Exercise an absent header, not httpx's default */*.
    origin = 'http://127.0.0.1:5123'
    for path in ('/show/ses123/src/item[1].js', f'/p/{share}/item[1].png', '/_show-runtime/vendor/abc/a.js?extra'):
        for accept in ('text/html', '*/*', None):
            for method in ('GET', 'HEAD'):
                headers = {'Accept': accept} if accept else {}
                response = client.request(method, path, base_url=origin, headers=headers)
                assert response.status_code == 404
                expected = 'text/html' if accept == 'text/html' else 'application/json'
                assert response.headers['content-type'].startswith(expected)
                assert 'no-store' in response.headers['cache-control']
                if method == 'HEAD':
                    assert not response.content
                elif accept == 'text/html':
                    assert b'<h1>' in response.content
                else:
                    assert response.get_json() == {'error': 'not_found'}
    for headers, expected in (
        ({'Sec-Fetch-Dest': 'document'}, 'text/html'),
        ({'Sec-Fetch-Dest': 'iframe', 'Accept': '*/*'}, 'text/html'),
        ({'Sec-Fetch-Mode': 'navigate', 'Accept': '*/*'}, 'text/html'),
        ({'Sec-Fetch-Dest': 'document', 'Accept': 'application/json, */*'}, 'application/json'),
        ({'Sec-Fetch-Mode': 'navigate', 'Accept': 'text/html;q=0, */*'}, 'application/json'),
    ):
        response = client.get('/show/ses123/src/item[1].js', base_url=origin, headers=headers)
        assert response.status_code == 404 and response.headers['content-type'].startswith(expected)
    assert not seen

    async def missing(self, request):
        return httpx.Response(404, text='Not found') if request.url.path.endswith('typed.js') else httpx.Response(404)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', missing)
    for prefix in ('/show/ses123/', f'/p/{share}/', '/_show-runtime/vendor/abc/'):
        response = client.get(prefix + 'empty.js', base_url=origin)
        assert response.status_code == 404 and response.get_json() == {'error': 'not_found'}
        typed = client.get(prefix + 'typed.js', base_url=origin)
        assert typed.status_code == 404 and typed.text == 'Not found'


async def test_show_runtime_refusal_log(tmp_path, caplog, monkeypatch):
    from core import show_runtime_address as addresses

    now = 100.0
    monkeypatch.setattr(addresses, 'monotonic', lambda: now)
    monkeypatch.setattr(addresses, '_refusals', addresses.OrderedDict())
    caplog.set_level('INFO', logger=addresses.__name__)

    async def refused(page, name, accept=''):
        path = f'/sessions/{page}/app/{name}?private=value'
        assert await addresses.runtime_address(path, workspace_root=tmp_path, accept=accept) is None

    await refused('ses1', 'a\nb' + 'x' * 140)
    await refused('ses1', 'a//b')
    await refused('ses1', '@id/demo', 'text/html, */*')
    await refused('ses1', 'bad[1]', '*/*')
    await refused('ses2', 'bad[2]', 'application/json;private=value')
    now += 10
    await refused('ses1', 'bad[3]')
    lines = [r.getMessage() for r in caplog.records if r.name == addresses.__name__]
    assert [line.split('reason=')[-1].split()[0] for line in lines] == ['form', 'query', 'name', 'name', 'name']
    assert [line.split('status=404 accept=')[-1] for line in lines] == ['none', 'html', 'any', 'other', 'none']
    assert 'page=ses1 name=a\\nb' + 'x' * 116 + ' reason=form' in lines[0]
    assert all('private' not in line and len(line.splitlines()) == 1 for line in lines)


async def test_show_runtime_address_filter_prewarm(runtime):
    _, _, seen = runtime
    manager = show_runtime.get_show_runtime_manager()
    envelope = show_runtime.ShowRuntimeProtocolEnvelope(show_runtime.ShowRuntimeContext.PRIVATE)
    path = '/sessions/ses123/app/'
    result = await manager._prewarm_session_module_graph(
        'ses123', runtime_path=path, envelope=envelope, base_path='/show/ses123/',
        seed_responses=[(path, httpx.Response(200, headers={'content-type': 'text/javascript'},
                                           text='import "/show/ses123/src/a.js"; import "/show/ses123/src/b.js?demo";'))],
    )
    assert result.available
    assert seen == [('GET', path + name, None) for name in ('src/main.tsx', 'src/a.js', 'src/b.js')]


def test_show_runtime_address_filter_post_and_vendor(runtime):
    _, _, seen = runtime
    client = ui_server.app.test_client()
    origin = 'http://127.0.0.1:5123'
    headers = csrf_headers(client, origin)
    for suffix, status in [('api/item?tag=%5Bblue%5D', 200), ('api/item%252525255b', 404)]:
        response = client.post('/show/ses123/' + suffix, base_url=origin, headers=headers, json={})
        assert response.status_code == status
    assert seen.pop() == ('POST', '/sessions/ses123/app/api/item?tag=%5Bblue%5D', None)
    vendor = '/_show-runtime/vendor/abc123/index.js'
    assert client.get(vendor + '?v=1', base_url=origin).status_code == 200
    assert seen.pop() == ('GET', vendor + '?v=1', None)
    for suffix in ('?v=%5B', '?import&extra', '%2560'):
        assert client.get(vendor + suffix, base_url=origin).status_code == 404
    assert not seen
