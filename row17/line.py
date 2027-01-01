"""A line on 127.0.0.1 that is slow for the engine's hosts from the moment it is told so."""
import socket
import socketserver
import threading
import time

SLOW_HOSTS = ("dl.avibe.bot", "github.com", "githubusercontent.com")
RATE, passed = [0], []  # bytes a second; 0 is as it comes
OFF_UNTIL = [0.0]  # no net before this moment
BREAK = {}  # after so many bytes a connection to SLOW_HOSTS is cut ("cut") or says nothing more ("stall")
SILENT, held = set(), []  # hosts that are reached and then never say a word: the handshake hangs


class Line(socketserver.BaseRequestHandler):
    def handle(self):
        if time.monotonic() < OFF_UNTIL[0]:
            return
        head = b""
        while b"\r\n\r\n" not in head:
            piece = self.request.recv(4096)
            if not piece:
                return
            head += piece
        host, port = head.split()[1].decode().rsplit(":", 1)
        if host in SILENT:
            held.append((host, time.strftime("%H:%M:%S")))
            self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            while self.request.recv(65536):
                pass
            return
        with socket.create_connection((host, int(port)), 30) as far:
            self.request.sendall(b"HTTP/1.1 200 OK\r\n\r\n")

            def up():
                try:
                    while data := self.request.recv(65536):
                        far.sendall(data)
                except OSError:
                    pass

            threading.Thread(target=up, daemon=True).start()
            total, opened, rate = 0, time.monotonic(), RATE[0] if host.endswith(SLOW_HOSTS) else 0
            while data := far.recv(16384):
                self.request.sendall(data)
                total += len(data)
                if BREAK and host.endswith(SLOW_HOSTS) and total > BREAK["after"]:
                    held.append((host, total, BREAK["how"], time.strftime("%H:%M:%S")))
                    while BREAK["how"] == "stall" and self.request.recv(65536):
                        pass
                    return
                if rate:
                    time.sleep(len(data) / rate)
            passed.append((host, total, round(time.monotonic() - opened, 1), time.strftime("%H:%M:%S")))


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = allow_reuse_address = True

    def handle_error(self, *_):
        pass


def open_line():
    server = Server(("127.0.0.1", 0), Line)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"
