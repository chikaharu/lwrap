#!/usr/bin/env python3
"""A small Playwright MCP server intended to run inside an lwrap room.

The server is deliberately separate from mcp_server.py: lwrap remains the
room/runtime layer, while this process owns one persistent browser profile.
Install Playwright and its Chromium runtime in the room before starting it.
"""
import base64
import json
import os
import sys
import threading
import time
from urllib.parse import urlsplit

SERVER_NAME = "lwrap-browser"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2024-11-05"
MAX_TEXT = 200_000
MAX_SCREENSHOT = 8 * 1024 * 1024


def validate_url(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("url_required")
    value = value.strip()
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("http_or_https_url_required")
    if parsed.username or parsed.password:
        raise ValueError("credentials_in_url_refused")
    return value


def _playwright_import_error():
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:
        return "playwright_unavailable"
    return None


class BrowserSession:
    def __init__(self):
        self.playwright = None
        self.context = None
        self.page = None
        self.lock = threading.RLock()

    def open(self, url, headless=True):
        url = validate_url(url)
        with self.lock:
            if self.context is None:
                try:
                    from playwright.sync_api import sync_playwright
                except Exception as exc:
                    raise RuntimeError("playwright_unavailable: install playwright in the room") from exc
                profile = os.environ.get("LWRAP_BROWSER_PROFILE", "/work/browser-profile")
                os.makedirs(profile, mode=0o700, exist_ok=True)
                self.playwright = sync_playwright().start()
                self.context = self.playwright.chromium.launch_persistent_context(
                    user_data_dir=profile,
                    headless=bool(headless),
                    args=["--no-first-run", "--no-default-browser-check"],
                )
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
            response = self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
            return {
                "url": self.page.url,
                "title": self.page.title(),
                "status": response.status if response else None,
                "profile": os.environ.get("LWRAP_BROWSER_PROFILE", "/work/browser-profile"),
            }

    def navigate(self, url):
        url = validate_url(url)
        with self.lock:
            page = self._page()
            response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            return {"url": page.url, "title": page.title(),
                    "status": response.status if response else None}

    def inspect(self, selector="body"):
        with self.lock:
            page = self._page()
            locator = page.locator(selector).first
            text = locator.inner_text(timeout=10000)
            return {"url": page.url, "title": page.title(),
                    "selector": selector, "text": text[:MAX_TEXT]}

    def screenshot(self, full_page=False):
        with self.lock:
            page = self._page()
            data = page.screenshot(full_page=bool(full_page), type="png")
            if len(data) > MAX_SCREENSHOT:
                raise RuntimeError("screenshot_too_large")
            return data

    def send(self, selector, message, submit=True):
        if not isinstance(selector, str) or not selector:
            raise ValueError("selector_required")
        if not isinstance(message, str):
            raise ValueError("message_must_be_text")
        with self.lock:
            locator = self._page().locator(selector).first
            locator.fill(message, timeout=15000)
            if submit:
                locator.press("Enter", timeout=15000)
            return {"submitted": bool(submit), "selector": selector,
                    "characters": len(message), "url": self.page.url}

    def receive(self, selector, timeout_ms=30000):
        if not isinstance(selector, str) or not selector:
            raise ValueError("selector_required")
        if not isinstance(timeout_ms, int) or timeout_ms < 0 or timeout_ms > 120000:
            raise ValueError("timeout_ms_out_of_range")
        with self.lock:
            locator = self._page().locator(selector).last
            locator.wait_for(state="visible", timeout=timeout_ms)
            return {"selector": selector, "text": locator.inner_text()[:MAX_TEXT],
                    "url": self.page.url}

    def close(self):
        with self.lock:
            if self.context is not None:
                self.context.close()
            if self.playwright is not None:
                self.playwright.stop()
            self.context = self.playwright = self.page = None
            return {"closed": True}

    def _page(self):
        if self.page is None:
            raise RuntimeError("browser_not_open")
        return self.page


SESSION = BrowserSession()


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


TOOLS = [
    {"name": "browser_open", "description": "Start the persistent browser in this lwrap room and open an HTTP(S) page.",
     "inputSchema": _schema({"url": {"type": "string"}, "headless": {"type": "boolean"}}, ["url"])},
    {"name": "browser_navigate", "description": "Navigate the active browser page to an HTTP(S) URL.",
     "inputSchema": _schema({"url": {"type": "string"}}, ["url"])},
    {"name": "browser_inspect", "description": "Read visible text from a CSS selector on the active page.",
     "inputSchema": _schema({"selector": {"type": "string"}}, [])},
    {"name": "browser_screenshot", "description": "Capture the active page as a PNG image.",
     "inputSchema": _schema({"full_page": {"type": "boolean"}}, [])},
    {"name": "browser_close", "description": "Close the browser and release its profile lock.",
     "inputSchema": _schema({}, [])},
    {"name": "webchat_send", "description": "Fill a CSS-selected chat input and optionally press Enter. Supply the selector explicitly.",
     "inputSchema": _schema({"selector": {"type": "string"}, "message": {"type": "string"}, "submit": {"type": "boolean"}},
                            ["selector", "message"])},
    {"name": "webchat_receive", "description": "Wait for the last visible element matching a CSS selector and return its text.",
     "inputSchema": _schema({"selector": {"type": "string"}, "timeout_ms": {"type": "integer"}},
                            ["selector"])},
]
TOOL_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def _text_result(value, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "isError": is_error}


def call_tool(name, args):
    if name == "browser_open":
        return _text_result(SESSION.open(args["url"], args.get("headless", True)))
    if name == "browser_navigate":
        return _text_result(SESSION.navigate(args["url"]))
    if name == "browser_inspect":
        return _text_result(SESSION.inspect(args.get("selector", "body")))
    if name == "browser_screenshot":
        raw = SESSION.screenshot(args.get("full_page", False))
        return {"content": [{"type": "image", "data": base64.b64encode(raw).decode("ascii"),
                             "mimeType": "image/png"}], "isError": False}
    if name == "browser_close":
        return _text_result(SESSION.close())
    if name == "webchat_send":
        return _text_result(SESSION.send(args["selector"], args["message"], args.get("submit", True)))
    if name == "webchat_receive":
        return _text_result(SESSION.receive(args["selector"], args.get("timeout_ms", 30000)))
    return _text_result({"error": "unknown_tool", "tool": name}, True)


def handle(request):
    if not isinstance(request, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid_request"}}
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": req_id, "result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}}
    if method == "notifications/initialized" or "id" not in request:
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOL_BY_NAME:
            return {"jsonrpc": "2.0", "id": req_id,
                    "result": _text_result({"error": "unknown_tool", "tool": name}, True)}
        try:
            result = call_tool(name, params.get("arguments") or {})
        except Exception as exc:
            result = _text_result({"error": str(exc)}, True)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    return {"jsonrpc": "2.0", "id": req_id,
            "error": {"code": -32601, "message": "method_not_found: " + str(method)}}


def serve(instream, outstream):
    for line in instream:
        try:
            request = json.loads(line)
            response = handle(request)
        except Exception as exc:
            response = {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": str(exc)}}
        if response is not None:
            outstream.write(json.dumps(response, ensure_ascii=False) + "\n")
            outstream.flush()


def main():
    try:
        serve(sys.stdin, sys.stdout)
    finally:
        try:
            SESSION.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
