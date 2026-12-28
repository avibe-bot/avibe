import { createServer } from 'node:https';
import { createServer as createTcpServer, connect } from 'node:net';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
const [key, cert] = process.argv.slice(2).map(file => readFileSync(file));
const server = createServer({ key, cert }, (req, res) => {
  console.log(req.method, req.headers.host, req.url, req.socket.servername);
  if (req.url === '/boot') {
    res.writeHead(200, {'Content-Type':'text/html','Set-Cookie':'session=test; Secure; HttpOnly; SameSite=Strict','Cache-Control':'no-store'});
    res.end(`<!doctype html><link rel="icon" href="data:,"><script>
      const cookie = fetch('/cookie').then(r => r.text());
      const events = new Promise(resolve => { const source = new EventSource('/events'); source.onmessage = e => { source.close(); resolve(e.data); }; });
      const ws = new Promise(resolve => { const socket = new WebSocket('wss://' + location.host + '/ws'); socket.onmessage = e => { socket.close(); resolve(e.data); }; });
      Promise.all([cookie, events, ws]).then(parts => { document.title = ['PROBE_OK', ...parts].join(' '); });
    </script>`);
  } else if (req.url === '/cookie') {
    res.end(req.headers.cookie === 'session=test' ? 'HTTPS cookie' : 'BAD COOKIE');
  } else if (req.url === '/events') {
    res.writeHead(200, {'Content-Type':'text/event-stream','Cache-Control':'no-cache'});
    res.end('data: SSE\n\n');
  } else if (req.url === '/other') {
    res.writeHead(200, {'Content-Type':'text/html'});
    res.end('<!doctype html><title>OTHER_OK</title>');
  } else {
    res.writeHead(404).end();
  }
});
server.on('upgrade', (req, socket) => {
  console.log('Upgrade', req.headers.host, req.url, req.socket.servername);
  const accept = createHash('sha1').update(req.headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
  socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ' + accept + '\r\n\r\n');
  socket.write(Buffer.from([0x81, 3, 87, 83, 83]));
  socket.on('data', () => socket.end());
});
const systemProxy = createTcpServer(client => {
  client.once('data', data => {
    const end = data.indexOf('\r\n\r\n');
    const request = data.toString().split('\r\n')[0];
    if (end < 0 || request !== 'CONNECT instance.example:443 HTTP/1.1') {
      client.end('HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n');
      return;
    }
    console.log('System proxy:', request);
    const upstream = connect(48793, '127.0.0.1', () => {
      client.write('HTTP/1.1 200 Connection Established\r\n\r\n');
      upstream.write(data.subarray(end + 4));
      client.pipe(upstream).pipe(client);
    });
    upstream.on('error', () => client.destroy());
    client.on('error', () => upstream.destroy());
  });
});
server.listen(48793, '127.0.0.1', () => {
  systemProxy.listen(48794, '127.0.0.1', () => console.log('READY'));
});
