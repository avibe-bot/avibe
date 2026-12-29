#!/usr/bin/env python3
"""Standalone headless Playwright check for rc39 row 10: unreadable partner history reset UI.

Checks against the installed wheel UI served on loopback by the synthetic fixture service:
1. The failed Turn's unreadable-history notice is told once (DOM + API messages readback).
2. The in-transcript "Reset conversation" action is offered on that failure row.
3. A person can accept it via the confirmation dialog (POST /api/sessions/<id>/reset -> 200),
   the quiet "Conversation reset" divider appears, the failure row's Reset button disappears,
   and a page reload preserves the divider with the failure still told once.

Safety boundaries:
- Headless Chromium only; loopback-only network fence; no window focus; no Keychain.
- Both native (navigator.clipboard) and fallback (document.execCommand) clipboard paths stubbed.
- No screenshots, traces, HARs, downloads, or saved pages (pre-save masking N/A).
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import re
import sys
from urllib.parse import quote, urlparse

from playwright.sync_api import Page, sync_playwright

SAFE_STATE_RE = re.compile(r"^[A-Za-z0-9_:-]+$")
HTTP_STATUS_RE = re.compile(r"status of (\d{3})\b")

API_AREA_PREFIXES: tuple[tuple[str, str], ...] = (
    ("/api/vault", "api_vault"),
    ("/api/models", "api_models"),
    ("/api/sessions", "api_sessions"),
    ("/api/bots", "api_bots"),
    ("/api/inbox", "api_inbox"),
    ("/api/version", "api_version"),
    ("/api/update", "api_version"),
    ("/api/remote", "api_remote"),
    ("/api/devices", "api_remote"),
    ("/api/mail", "api_mail"),
    ("/api/show-pages", "api_show"),
    ("/api/show", "api_show"),
    ("/api/push", "api_push"),
    ("/api/notifications", "api_push"),
    ("/api/skills", "api_harness"),
    ("/api/mcp", "api_harness"),
    ("/api/harness", "api_harness"),
    ("/api/apps", "api_apps"),
    ("/api/files", "api_apps"),
    ("/api/voice", "api_voice"),
    ("/api/speech", "api_voice"),
    ("/api/events", "api_stream"),
    ("/api/config", "api_core"),
    ("/api/status", "api_core"),
    ("/api/session", "api_core"),
    ("/api/projects", "api_projects"),
    ("/api/agents", "api_agents"),
    ("/api/channels", "api_channels"),
    ("/api/permissions", "api_access"),
    ("/api/access", "api_access"),
)


def _classify_http_area(url: str) -> str:
    path = urlparse(url).path or "/"
    for prefix, tag in API_AREA_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return tag
    if path.startswith("/api/"):
        return "api_other"
    return "asset"


def _classify_console_error(text: str) -> str:
    match = HTTP_STATUS_RE.search(text)
    if match:
        return f"ce_http_{match.group(1)}"
    if "ERR_BLOCKED_BY_CLIENT" in text:
        return "ce_blocked"
    if "ERR_ABORTED" in text:
        return "ce_aborted"
    if "net::ERR_" in text:
        return "ce_net"
    if "ErrorBoundary" in text or "The above error occurred" in text or "Uncaught" in text:
        return "ce_react_boundary"
    if "Warning:" in text or "same key" in text:
        return "ce_react_warn"
    if "[AuthGuard]" in text:
        return "ce_auth"
    if "[inbox]" in text:
        return "ce_inbox"
    if "[API Error]" in text:
        return "ce_api_error"
    if "[API]" in text:
        return "ce_api"
    if "Failed to check version" in text or "Failed to load config" in text or "desktop update" in text:
        return "ce_version"
    if "Failed to fetch status" in text:
        return "ce_status"
    if "[vault]" in text:
        return "ce_vault"
    if "Content Security Policy" in text or "Refused to " in text:
        return "ce_csp"
    return "ce_other"


def _format_browser_error_state(
    console_buckets: Counter[str],
    http_buckets: Counter[str],
    net_buckets: Counter[str],
) -> str:
    total = sum(console_buckets.values())
    parts = [f"c:{total}"]
    for counter, limit in ((console_buckets, 4), (http_buckets, 6), (net_buckets, 3)):
        for key, count in sorted(counter.items(), key=lambda item: (-item[1], item[0]))[:limit]:
            parts.append(f"{key}:{count}")
    return "-".join(parts)

COPY = {
    "en": {
        "unreadable_partner": (
            "This chat's history can't be loaded. Reset it, and it can go on chatting with you: "
            "it lets go of what you are talking about now; long-term memory, topics and messages stay."
        ),
        "reset_button": "Reset conversation",
        "confirm_button": "Reset",
        "divider": "Conversation reset",
        "send_label": "Send",
    },
    "zh": {
        "unreadable_partner": (
            "这个对话的历史记录加载不出来。重置一下，它就能接着陪你聊："
            "手上正聊的它会放下，长期记忆、话题和聊天记录都还在。"
        ),
        "reset_button": "重置对话",
        "confirm_button": "重置",
        "divider": "已重置对话",
        "send_label": "发送",
    },
}

CLIPBOARD_STUB_SCRIPT = """
(() => {
  const noop = async () => undefined;
  const noopText = async () => '';
  const noopRead = async () => [];
  const fakeClipboard = Object.freeze({
    writeText: noop,
    readText: noopText,
    write: noop,
    read: noopRead,
  });
  try {
    Object.defineProperty(navigator, 'clipboard', {
      value: fakeClipboard,
      configurable: true,
      writable: false,
    });
  } catch (_) {}
  const origExecCommand = document.execCommand ? document.execCommand.bind(document) : null;
  document.execCommand = function (commandId, showUI, value) {
    const cmd = String(commandId || '').toLowerCase();
    if (cmd === 'copy' || cmd === 'cut' || cmd === 'paste') {
      return false;
    }
    return origExecCommand ? origExecCommand(commandId, showUI, value) : false;
  };
})();
"""


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _is_loopback(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


def _fetch_session_messages(page: Page, session_id: str) -> list[dict]:
    path = f"/api/sessions/{quote(session_id, safe='')}/messages"
    payload = page.evaluate(
        """async (apiPath) => {
          const res = await fetch(apiPath, { credentials: 'same-origin' });
          if (!res.ok) throw new Error(`GET ${apiPath} failed: ${res.status}`);
          return await res.json();
        }""",
        path,
    )
    return list(payload.get("messages") or [])


def run_check(
    *,
    base_url: str,
    session_id: str,
    lang: str,
    send_message: str | None,
    timeout_ms: int,
) -> dict[str, object]:
    base = base_url.rstrip("/")
    _assert(_is_loopback(base), "non_loopback_base_url")
    _assert(lang in COPY, "unsupported_lang")
    strings = COPY[lang]

    chat_url = f"{base}/chat/{quote(session_id, safe='')}"
    reset_path = f"/api/sessions/{quote(session_id, safe='')}/reset"
    encoded_sid = quote(session_id, safe="")
    # Strictly attributed expected responses on an unpaired headless loopback fixture:
    # - GET /api/show-pages/<sid>/access -> 404 (ChatPage probeShowPageAccess when session has no Show Page)
    # - GET /api/sessions/<sid>/browser-handovers -> 404 (browser-channel extension disabled)
    # - GET /api/devices/requests/pending -> 403 (unpaired local fixture has no paired device viewer)
    expected_http_responses: set[tuple[str, str, int]] = {
        ("GET", f"/api/show-pages/{encoded_sid}/access", 404),
        ("GET", f"/api/sessions/{encoded_sid}/browser-handovers", 404),
        ("GET", "/api/devices/requests/pending", 403),
    }
    expected_http_seen: Counter[int] = Counter()
    expected_device_api_errors = 0
    console_buckets: Counter[str] = Counter()
    http_error_buckets: Counter[str] = Counter()
    net_error_buckets: Counter[str] = Counter()
    page_errors: list[str] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            accept_downloads=False,
            locale="zh-CN" if lang == "zh" else "en-US",
        )
        # Stub both native and fallback clipboard paths and lock UI language before any page script runs.
        context.add_init_script(CLIPBOARD_STUB_SCRIPT)
        context.add_init_script(
            f"try {{ window.localStorage.setItem('i18nextLng', {json.dumps(lang)}); }} catch (_) {{}}"
        )

        # Loopback-only fence: never allow requests to leave the runner.
        def _route_fence(route) -> None:
            req_url = route.request.url
            if req_url.startswith(("data:", "blob:", "about:")) or _is_loopback(req_url):
                route.continue_()
            else:
                net_error_buckets["net_fenced"] += 1
                route.abort("blockedbyclient")

        context.route("**/*", _route_fence)

        page = context.new_page()
        page.set_default_timeout(timeout_ms)

        def _on_console(msg) -> None:
            nonlocal expected_device_api_errors
            if msg.type != "error":
                return
            if msg.text.startswith("[API Error] /api/devices/requests/pending"):
                expected_device_api_errors += 1
                return
            console_buckets[_classify_console_error(msg.text)] += 1

        def _on_response(resp) -> None:
            if resp.status < 400:
                return
            path = urlparse(resp.url).path or "/"
            key = (resp.request.method.upper(), path, resp.status)
            if key in expected_http_responses:
                expected_http_seen[resp.status] += 1
                return
            area = _classify_http_area(resp.url)
            http_error_buckets[f"http_{area}_{resp.status}"] += 1

        def _on_request_failed(req) -> None:
            err = str(req.failure or "")
            if "ERR_BLOCKED_BY_CLIENT" in err:
                return
            if "ERR_ABORTED" in err:
                net_error_buckets["net_aborted"] += 1
            else:
                net_error_buckets["net_failed"] += 1

        page.on("console", _on_console)
        page.on("response", _on_response)
        page.on("requestfailed", _on_request_failed)
        page.on("pageerror", lambda err: page_errors.append(type(err).__name__))

        stage = "init"
        try:
            stage = "goto_chat"
            # Do not wait for networkidle: the Workbench keeps a live SSE stream open.
            page.goto(chat_url, wait_until="domcontentloaded")

            stage = "wait_transcript"
            transcript = page.get_by_test_id("chat-transcript")
            transcript.wait_for(state="visible")
            _assert(
                f"/chat/{quote(session_id, safe='')}" in page.url,
                "redirected_away_from_partner_chat",
            )

            if send_message is not None:
                stage = "send_message"
                composer = page.locator("main textarea").first
                composer.wait_for(state="visible")
                composer.fill(send_message)
                send_btn = page.locator(f'main button[aria-label="{strings["send_label"]}"]').first
                send_btn.wait_for(state="visible")
                send_btn.click()

            # 1. Verify the unreadable-history notice is told once inside the transcript.
            stage = "wait_notice"
            notice_locator = transcript.get_by_text(strings["unreadable_partner"], exact=False)
            notice_locator.first.wait_for(state="visible")
            dom_told_before = notice_locator.count()
            _assert(dom_told_before == 1, f"dom_notice_count_before:{dom_told_before}")

            stage = "check_api_before"
            api_msgs_before = _fetch_session_messages(page, session_id)
            unreadable_rows_before = [
                row
                for row in api_msgs_before
                if row.get("type") == "notify"
                and (row.get("metadata") or {}).get("event") == "backend_failure"
                and (row.get("metadata") or {}).get("error_kind") == "TranscriptError"
            ]
            _assert(
                len(unreadable_rows_before) == 1,
                f"api_transcript_error_rows_before:{len(unreadable_rows_before)}",
            )
            _assert(
                strings["unreadable_partner"] in str(unreadable_rows_before[0].get("text") or ""),
                "api_transcript_error_copy_mismatch",
            )

            # 2. Verify in-transcript Reset conversation button is offered on the failure row.
            stage = "wait_reset_button"
            reset_btn = transcript.get_by_role("button", name=strings["reset_button"], exact=True)
            reset_btn.first.wait_for(state="visible")
            _assert(reset_btn.count() == 1, f"reset_button_count_before:{reset_btn.count()}")
            _assert(reset_btn.first.is_enabled(), "reset_button_disabled")

            # 3. Person accepts reset through the confirmation dialog.
            stage = "open_reset_dialog"
            reset_btn.first.click()
            dialog = page.get_by_role("dialog")
            dialog.wait_for(state="visible")
            confirm_btn = dialog.get_by_role("button", name=strings["confirm_button"], exact=True)
            confirm_btn.wait_for(state="visible")
            _assert(confirm_btn.is_enabled(), "confirm_button_disabled")

            stage = "confirm_reset_post"
            with page.expect_response(
                lambda resp: urlparse(resp.url).path == reset_path and resp.request.method == "POST"
            ) as resp_info:
                confirm_btn.click()

            reset_resp = resp_info.value
            reset_status = reset_resp.status
            csrf_sent = bool(reset_resp.request.headers.get("x-vibe-csrf-token"))
            reset_body = reset_resp.json()
            _assert(reset_status == 200, f"reset_post_status:{reset_status}")
            _assert(reset_body.get("ok") is True, "reset_response_not_ok")
            _assert(reset_body.get("session_id") == session_id, "reset_session_id_mismatch")
            _assert(isinstance(reset_body.get("message_id"), str) and reset_body["message_id"], "reset_missing_message_id")
            _assert(isinstance(reset_body.get("reset_at"), str) and reset_body["reset_at"], "reset_missing_reset_at")

            # Dialog closes, quiet divider renders, and failure row's Reset button disappears.
            stage = "wait_dialog_hidden"
            dialog.wait_for(state="hidden")
            stage = "wait_divider"
            divider = transcript.get_by_role("separator").filter(has_text=strings["divider"])
            divider.first.wait_for(state="visible")
            _assert(divider.count() == 1, f"divider_count_before_reload:{divider.count()}")
            stage = "wait_reset_button_detached"
            reset_btn.first.wait_for(state="detached")
            _assert(reset_btn.count() == 0, f"reset_button_count_after_reset:{reset_btn.count()}")

            # 4. Reload once to confirm divider persists and failed Turn is still told once.
            stage = "reload_chat"
            page.reload(wait_until="domcontentloaded")
            transcript.wait_for(state="visible")
            stage = "check_after_reload"
            divider.first.wait_for(state="visible")
            _assert(divider.count() == 1, f"divider_count_after_reload:{divider.count()}")
            dom_told_after = notice_locator.count()
            _assert(dom_told_after == 1, f"dom_notice_count_after_reload:{dom_told_after}")
            _assert(reset_btn.count() == 0, f"reset_button_count_after_reload:{reset_btn.count()}")

            stage = "check_api_after_reload"
            api_msgs_after = _fetch_session_messages(page, session_id)
            unreadable_rows_after = [
                row
                for row in api_msgs_after
                if row.get("type") == "notify"
                and (row.get("metadata") or {}).get("event") == "backend_failure"
                and (row.get("metadata") or {}).get("error_kind") == "TranscriptError"
            ]
            reset_rows_after = [
                row
                for row in api_msgs_after
                if row.get("type") == "notify"
                and (row.get("metadata") or {}).get("event") == "conversation_reset"
            ]
            _assert(
                len(unreadable_rows_after) == 1,
                f"api_transcript_error_rows_after:{len(unreadable_rows_after)}",
            )
            _assert(
                len(reset_rows_after) == 1,
                f"api_reset_divider_rows_after:{len(reset_rows_after)}",
            )
            stage = "check_browser_errors"
            # Reconcile Chromium console errors 1-to-1 against exact attributed expected HTTP responses.
            unattributed_console: Counter[str] = Counter(console_buckets)
            attributed_404 = min(unattributed_console.get("ce_http_404", 0), expected_http_seen.get(404, 0))
            if attributed_404:
                unattributed_console["ce_http_404"] -= attributed_404
                if unattributed_console["ce_http_404"] == 0:
                    del unattributed_console["ce_http_404"]
            attributed_403 = min(unattributed_console.get("ce_http_403", 0), expected_http_seen.get(403, 0))
            if attributed_403:
                unattributed_console["ce_http_403"] -= attributed_403
                if unattributed_console["ce_http_403"] == 0:
                    del unattributed_console["ce_http_403"]
            excess_device_api = max(0, expected_device_api_errors - expected_http_seen.get(403, 0))
            if excess_device_api:
                unattributed_console["ce_api_error"] += excess_device_api
            attributed_device_api = expected_device_api_errors - excess_device_api

            unattributed_net: Counter[str] = Counter(
                {k: v for k, v in net_error_buckets.items() if k != "net_aborted"}
            )
            unattributed_console_total = sum(unattributed_console.values())
            unattributed_http_total = sum(http_error_buckets.values())
            unattributed_net_total = sum(unattributed_net.values())
            _assert(
                unattributed_console_total == 0 and unattributed_http_total == 0 and unattributed_net_total == 0,
                _format_browser_error_state(unattributed_console, http_error_buckets, unattributed_net),
            )
            _assert(not page_errors, f"page_error_count:{len(page_errors)}")

            return {
                "ok": True,
                "session_id": session_id,
                "lang": lang,
                "dom_told_before": dom_told_before,
                "dom_told_after_reload": dom_told_after,
                "api_transcript_error_rows": len(unreadable_rows_after),
                "api_reset_divider_rows": len(reset_rows_after),
                "reset_post_status": reset_status,
                "csrf_header_sent": csrf_sent,
                "reset_message_id": reset_body["message_id"],
                "reset_at": reset_body["reset_at"],
                "divider_visible_after_reload": True,
                "reset_button_gone_after_reset": True,
                "unattributed_console_error_count": unattributed_console_total,
                "unattributed_http_error_count": unattributed_http_total,
                "unattributed_net_error_count": unattributed_net_total,
                "attributed_expected_errors": {
                    "http_404_absent_feature": attributed_404,
                    "http_403_unpaired_devices": attributed_403,
                    "console_api_error_unpaired_devices": attributed_device_api,
                },
                "page_error_count": len(page_errors),
                "clipboard_isolated": True,
                "clipboard_stubbed_paths": ["navigator.clipboard", "document.execCommand"],
                "screenshots_saved": 0,
                "pages_saved": 0,
                "pre_save_masking": "N/A (no screenshots or pages saved)",
            }
        except BaseException as exc:
            raw_state = str(exc) if isinstance(exc, AssertionError) else type(exc).__name__
            if stage in {"goto_chat", "wait_transcript", "reload_chat"} and not isinstance(exc, AssertionError):
                path = urlparse(page.url).path
                if path.startswith("/setup"):
                    raw_state = f"{raw_state}:route_setup"
                elif path.startswith("/login"):
                    raw_state = f"{raw_state}:route_login"
                elif path == "/":
                    raw_state = f"{raw_state}:route_root"
                elif not path.startswith("/chat/"):
                    raw_state = f"{raw_state}:route_other"
            state = raw_state if SAFE_STATE_RE.match(raw_state) else type(exc).__name__
            print(f"rc39-reset-ui: stage={stage} state={state}", file=sys.stderr)
            raise
        finally:
            context.close()
            browser.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify unreadable partner reset UI on hosted Linux.")
    parser.add_argument("--base-url", required=True, help="Loopback UI URL, e.g. http://127.0.0.1:8765")
    parser.add_argument("--session-id", required=True, help="Partner permanent session ID, e.g. ses_main")
    parser.add_argument("--lang", choices=sorted(COPY), default="en", help="UI/notice language (default: en)")
    parser.add_argument(
        "--send-message",
        default=None,
        help="Optional synthetic message to send via the composer to trigger the failed Turn on demand.",
    )
    parser.add_argument("--timeout-ms", type=int, default=15_000, help="Per-step Playwright timeout in ms.")
    args = parser.parse_args(argv)
    receipt = run_check(
        base_url=args.base_url,
        session_id=args.session_id,
        lang=args.lang,
        send_message=args.send_message,
        timeout_ms=args.timeout_ms,
    )
    print(json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
