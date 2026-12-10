"""Fixture-only HTTPS peer and closed CONNECT redirect for official-shaped grants.

The CONNECT listener never resolves a name or connects to the advertised host.
All authorities must match one case's literal allowlist; the only dial is to
this case's TLS listener on loopback. Outer egress denial is required as well.
"""

import asyncio
import ssl
import subprocess
from contextlib import asynccontextmanager

from aiohttp import web


@asynccontextmanager
async def tls_grant_peer(tmp_path, authorities, handler):
    leaf = tmp_path / 'synthetic.pem'
    key = tmp_path / 'synthetic.key'
    ca = tmp_path / 'synthetic-ca.pem'
    ca_key = tmp_path / 'synthetic-ca.key'
    csr = tmp_path / 'synthetic.csr'
    config = tmp_path / 'synthetic-ext.cnf'
    san = ','.join('DNS:' + h for h in sorted(authorities))
    config.write_text(f'subjectAltName={san}\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n')

    def openssl(*args):
        subprocess.run(['openssl', *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=15)

    openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-x509', '-days', '2', '-subj', '/CN=Fixture CA',
            '-addext', 'basicConstraints=critical,CA:TRUE', '-keyout', str(ca_key), '-out', str(ca))
    openssl('req', '-new', '-newkey', 'rsa:2048', '-nodes', '-subj', '/CN=Fixture peer', '-keyout', str(key),
            '-out', str(csr))
    openssl('x509', '-req', '-in', str(csr), '-CA', str(ca), '-CAkey', str(ca_key), '-set_serial', '1',
            '-days', '2', '-extfile', str(config), '-out', str(leaf))
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(leaf, key)
    app = web.Application()
    app.router.add_route('*', '/{path:.*}', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0, ssl_context=server_tls)
    await site.start()
    target, = runner.addresses
    approved = {f'{name}:443' for name in authorities}
    choices = []
    live = set()

    async def copy(reader, writer):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()

    async def redirect(reader, downstream):
        task = asyncio.current_task()
        live.add(task)
        upstream = None
        relays = []
        try:
            raw = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=5)
            method, authority, version = raw.split(b'\r\n', 1)[0].decode('ascii').split(' ')
            if method != 'CONNECT' or authority not in approved or version not in {'HTTP/1.0', 'HTTP/1.1'}:
                choices.append('rejected')
                downstream.write(b'HTTP/1.1 502 Fixture authority rejected\r\nContent-Length: 0\r\n\r\n')
                await downstream.drain()
                return
            choices.append(authority)
            response, upstream = await asyncio.open_connection(*target)
            downstream.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            await downstream.drain()
            relays = [asyncio.create_task(copy(reader, upstream)), asyncio.create_task(copy(response, downstream))]
            await asyncio.wait(relays, return_when=asyncio.FIRST_COMPLETED)
        except (ValueError, ConnectionError, TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            for relay in relays:
                relay.cancel()
            await asyncio.gather(*relays, return_exceptions=True)
            if upstream is not None:
                upstream.close()
            downstream.close()
            live.discard(task)

    listener = await asyncio.start_server(redirect, '127.0.0.1', 0)
    try:
        yield f'http://127.0.0.1:{listener.sockets[0].getsockname()[1]}', str(ca), choices
    finally:
        listener.close()
        await listener.wait_closed()
        tasks = tuple(live)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await runner.cleanup()
