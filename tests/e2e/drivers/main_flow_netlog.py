"""Project worker-private Chromium NetLogs to transport facts, never URLs, headers or bodies."""

from __future__ import annotations

import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit


def route(path: str) -> str:
    if path in {"/auth/login", "/auth/logout", "/api/session", "/api/events"}:
        return path
    return "turn-state" if path.endswith("/turn-state") else "other"


def response_fields(lines: list[str]) -> dict:
    status = re.match(r"HTTP/\S+ (\d{3})\b", lines[0]) if lines else None
    return {
        "status": int(status[1]) if status else None,
        "close": any(re.match(r"(?i)connection:.*\bclose\b", line) for line in lines),
    }


def report_netlog(path: Path) -> None:
    log = json.loads(path.read_bytes())
    constants = log["constants"]
    offset = int(constants["timeTickOffset"])
    names = {value: key for key, value in constants["logEventTypes"].items()}
    kinds = {value: key for key, value in constants["logSourceType"].items()}
    errors = {value: key for key, value in constants.get("netError", {}).items()}
    by_id = defaultdict(list)
    links = defaultdict(set)
    starts = []
    handles = []
    for event in log["events"]:
        source = event["source"]["id"]
        name = names[event["type"]]
        params = event.get("params") or {}
        ms = offset + int(event["time"])
        by_id[source].append((ms, name, params))
        dep = params.get("source_dependency")
        if name == "HTTP_STREAM_POOL_GROUP_HANDLE_CREATED" and isinstance(params.get("reuse_type"), int):
            handles.append((ms, params["reuse_type"]))
        if isinstance(dep, dict) and kinds.get(dep.get("type")) in {
            "HTTP_STREAM_JOB_CONTROLLER", "HTTP_STREAM_JOB", "HTTP_STREAM_POOL_JOB",
            "SSL_CONNECT_JOB", "TRANSPORT_CONNECT_JOB",
            "TCP_CONNECT_JOB", "TCP_STREAM_ATTEMPT", "TLS_STREAM_ATTEMPT", "SOCKET",
        }:
            links[source].add(dep["id"])
        if name == "SOCKET_IN_USE" and isinstance(dep, dict) and kinds.get(dep.get("type")) == "URL_REQUEST":
            # Socket use is logged on the socket, in the reverse direction.
            by_id[dep["id"]].append((ms, "BOUND_TO_SOCKET", {"source_dependency": event["source"]}))
            links[dep["id"]].add(source)
        if name == "URL_REQUEST_START_JOB" and "url" in params:
            url = urlsplit(params["url"])
            if url.hostname not in {"localhost", "inst-a.localhost", "inst-b.localhost"}:
                continue
            starts.append((source, route(url.path), url.port, len(by_id[source]) - 1))

    print("BSMOKE_NET", json.dumps({"events": len(log["events"]), "loopback_jobs": len(starts)}))
    for source, label, port, index in starts:
        # A navigation keeps its source ID across redirects. An END event
        # for URL_REQUEST_START_JOB isn't another job; look for its next URL.
        request = by_id[source][index:]
        for i, (_, name, params) in enumerate(request[1:], 1):
            if name == "URL_REQUEST_START_JOB" and "url" in params:
                request = request[:i]
                break
        start, end = request[0][0], request[-1][0]
        responses = [
            {"at_ms": t, **response_fields(p["headers"])}
            for t, n, p in request if n == "HTTP_TRANSACTION_READ_RESPONSE_HEADERS" and "headers" in p
        ]
        if label != "/auth/login" and not any(r["status"] == 401 for r in responses) and not any(
            p.get("net_error") == -375 for _, _, p in request
        ):
            continue
        # A pool attempt manager can serve multiple requests; crossing it
        # would mix their error counts. Walk only this hop's controller/jobs.
        related = {source}
        pending = [dep["id"] for _, _, p in request if isinstance(dep := p.get("source_dependency"), dict)
                   and dep.get("id") in links[source]]
        while pending:
            ident = pending.pop()
            if ident not in related:
                related.add(ident)
                pending.extend(links[ident] - related)
        # Keep errors *on this request* separate from stream jobs, including
        # speculative connections. A failed TLS attempt need not reach HTTP.
        counts = Counter()
        ports = set()
        max_allowed_bad_certs = None
        signals = ("RESTART", "REUSED", "BOUND_TO_SOCKET", "SEND_REQUEST_HEADERS", "CERTIFICATE_ERROR",
                   "HTTP_STREAM_JOB_CONTROLLER_BOUND", "HTTP_STREAM_REQUEST_BOUND_TO_JOB", "JOB_CONTROLLER_JOB_BOUND")
        for ident in related:
            for t, name, params in (request if ident == source else by_id[ident]):
                if name == "TCP_CONNECT" and t <= end and "source_address" in params:
                    peer = str(params["source_address"]).rsplit(":", 1)[-1]
                    if peer.isdecimal():
                        ports.add(int(peer))
                if not start <= t <= end:
                    continue
                if isinstance(params.get("allowed_bad_certs"), list):
                    max_allowed_bad_certs = max(max_allowed_bad_certs or 0, len(params["allowed_bad_certs"]))
                code = params.get("net_error")
                if code or any(key in name for key in signals):
                    scope = "request" if ident == source else "linked"
                    counts[f"{scope}:{name}:{errors.get(code, code or 0)}"] += 1
        print("BSMOKE_REQUEST", json.dumps({
            "route": label, "port": port, "id": source, "start_ms": start, "end_ms": end,
            "responses": responses[:5], "peers": sorted(ports), "counts": counts,
            "linked_max_allowed_bad_certs": max_allowed_bad_certs,
            "all_pool_reuse_types_during_window": Counter(kind for t, kind in handles if start <= t <= end),
        }))


def main(directory: Path) -> None:
    logs = list(directory.glob("net-*.json"))
    proxies = list(directory.glob("proxy-*.json"))
    print(f"BSMOKE_NET files={len(logs)} proxies={len(proxies)}")
    for path in proxies:
        proxy = json.loads(path.read_bytes())
        rows = proxy["rows"]
        logout = next((r["request_ms"] for r in rows if r.get("route") == "/auth/logout"), None)
        if logout is None:
            continue
        print("BSMOKE_PROXY", json.dumps({
            "port": proxy["port"], "connections": len(rows), "logout_ms": logout,
            "responses": sum("status" in r for r in rows), "close_headers": sum(bool(r.get("close")) for r in rows),
        }))
        for row in rows:
            if any(logout - 300 <= t <= logout + 2500 for k, t in row.items() if k.endswith("_ms")):
                print("BSMOKE_CONNECTION", json.dumps({"port": proxy["port"], **row}))
    for path in logs:
        try:
            report_netlog(path)
        except Exception as exc:
            # Even a JSON parsing exception could include input from the raw trace.
            print("BSMOKE_NET unavailable", type(exc).__name__)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
