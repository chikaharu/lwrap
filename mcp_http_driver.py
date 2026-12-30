#!/usr/bin/env python3
# mcp_http_driver.py -- generic Streamable HTTP driver for a stdio MCP server.
#
# The driver is deliberately not lwrap-specific. It spawns one stdio MCP
# server command, forwards JSON-RPC requests to it, and exposes the same
# server over HTTP so clients that only speak remote MCP (for example a
# ChatGPT custom connector) can connect:
#
#   LWRAP_HTTP_PASSWORD=... \
#   LWRAP_HTTP_PUBLIC_URL=https://example.invalid \
#   python3 mcp_http_driver.py --host 127.0.0.1 --port 8765 \
#       -- python3 mcp_server.py
#
# Then register https://example.invalid/mcp in the client. Put the driver
# behind an HTTPS reverse proxy or tunnel; the driver itself speaks plain
# HTTP on the bind address and refuses a non-localhost bind without a
# password.
#
# Authentication is single-user OAuth 2.1 shaped for MCP clients:
# dynamic client registration, authorization code with PKCE S256, a
# password form at /oauth/authorize, token and refresh grants at
# /oauth/token, and protected-resource metadata. A static bearer token
# from LWRAP_HTTP_TOKEN is also accepted for command-line clients.
# State is in memory only: restarting the driver revokes every token.
#
# Standard library only.

import argparse
import base64
import hashlib
import html
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HTTP_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26")
MAX_BODY = 1024 * 1024
CODE_TTL = 300
TOKEN_TTL = 3600


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class StdioMcp:
    """One child stdio MCP server, requests serialized under a lock."""

    def __init__(self, command):
        self.command = command
        self.lock = threading.Lock()
        self.proc = None
        self.next_id = 0

    def start(self):
        if self.proc is not None and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(
            self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=None, text=True, bufsize=1)

    def close(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()

    def request(self, payload):
        """Forward one JSON-RPC object. Return a response dict or None."""
        with self.lock:
            self.start()
            if "id" not in payload:  # notification
                self.proc.stdin.write(json.dumps(payload) + "\n")
                self.proc.stdin.flush()
                return None
            # Rewrite the id so concurrent HTTP sessions cannot collide
            # inside the child, then restore the client's id.
            self.next_id += 1
            inner_id = self.next_id
            inner = dict(payload)
            inner["id"] = inner_id
            self.proc.stdin.write(json.dumps(inner) + "\n")
            self.proc.stdin.flush()
            while True:
                line = self.proc.stdout.readline()
                if not line:
                    raise RuntimeError("stdio MCP server exited")
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict) and message.get("id") == inner_id:
                    message["id"] = payload.get("id")
                    return message
                # Server notifications (progress etc.) are dropped on
                # this transport; the result still arrives.


class Driver:
    def __init__(self, command, public_url, password, static_token,
                 allowed_rooms=(), denied_tools=()):
        self.mcp = StdioMcp(command)
        self.allowed_rooms = set(allowed_rooms)
        self.denied_tools = set(denied_tools)
        self.public_url = public_url.rstrip("/") if public_url else ""
        self.password = password or ""
        self.static_token = static_token or ""
        self.clients = {}
        self.codes = {}
        self.tokens = {}
        self.refresh = {}
        self.sessions = set()
        self.rate = {}
        self.lock = threading.Lock()

    def base(self, handler):
        if self.public_url:
            return self.public_url
        host = handler.headers.get("Host") or "127.0.0.1"
        return "http://" + host

    def rate_ok(self, handler, limit=20, window=60):
        ip = handler.headers.get("CF-Connecting-IP") or handler.client_address[0]
        now = time.time()
        with self.lock:
            hits = [x for x in self.rate.get(ip, []) if now - x < window]
            if len(hits) >= limit:
                self.rate[ip] = hits
                return False
            hits.append(now)
            self.rate[ip] = hits
            return True

    def authorized(self, handler):
        auth = handler.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            return False
        token = auth[7:].strip()
        if self.static_token and secrets.compare_digest(token, self.static_token):
            return True
        with self.lock:
            expiry = self.tokens.get(token)
        return bool(expiry and expiry > time.time())


def make_handler(driver):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "mcp-http-driver/1.0"

        def log_message(self, fmt, *args):
            sys.stderr.write("mcp-http-driver: %s\n" % (fmt % args))

        # -- helpers -------------------------------------------------
        def send_json(self, status, obj, extra=None):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def send_empty(self, status, extra=None):
            self.send_response(status)
            self.send_header("Content-Length", "0")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()

        def read_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                raise ValueError("body_too_large")
            return self.rfile.read(length) if length else b""

        def origin_ok(self):
            origin = self.headers.get("Origin")
            if not origin:
                return True
            allowed = {driver.base(self)}
            host = self.headers.get("Host") or ""
            allowed.add("http://" + host)
            allowed.add("https://" + host)
            return origin.rstrip("/") in allowed

        def unauthorized(self):
            meta = driver.base(self) + "/.well-known/oauth-protected-resource/mcp"
            self.send_json(401, {"error": "unauthorized"}, {
                "WWW-Authenticate":
                    'Bearer resource_metadata="%s"' % meta})

        # -- routes --------------------------------------------------
        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            base = driver.base(self)
            if path == "/healthz":
                return self.send_json(200, {"ok": True})
            if path in ("/.well-known/oauth-protected-resource",
                        "/.well-known/oauth-protected-resource/mcp"):
                return self.send_json(200, {
                    "resource": base + "/mcp",
                    "authorization_servers": [base],
                    "scopes_supported": ["mcp:read", "mcp:write"],
                    "bearer_methods_supported": ["header"],
                })
            if path == "/.well-known/oauth-authorization-server":
                return self.send_json(200, {
                    "issuer": base,
                    "authorization_endpoint": base + "/oauth/authorize",
                    "token_endpoint": base + "/oauth/token",
                    "registration_endpoint": base + "/oauth/register",
                    "scopes_supported": ["mcp:read", "mcp:write"],
                    "response_types_supported": ["code"],
                    "grant_types_supported":
                        ["authorization_code", "refresh_token"],
                    "token_endpoint_auth_methods_supported": ["none"],
                    "code_challenge_methods_supported": ["S256"],
                })
            if path == "/oauth/authorize":
                return self.authorize_form(parsed)
            if path == "/mcp":
                return self.send_empty(405, {"Allow": "POST, DELETE"})
            return self.send_json(404, {"error": "not_found"})

        def authorize_form(self, parsed):
            params = urllib.parse.parse_qs(parsed.query)
            flat = {k: v[0] for k, v in params.items()}
            if flat.get("response_type") != "code" or not flat.get("client_id") \
                    or not flat.get("redirect_uri") \
                    or not flat.get("code_challenge"):
                return self.send_json(400, {"error": "invalid_request"})
            hidden = "".join(
                '<input type="hidden" name="%s" value="%s">'
                % (html.escape(k, quote=True), html.escape(v, quote=True))
                for k, v in flat.items())
            page = ("<!doctype html><title>lwrap MCP</title>"
                    "<h1>Connect to lwrap MCP</h1>"
                    "<form method='post' action='/oauth/authorize'>"
                    + hidden +
                    "<label>Password <input type='password' name='password'"
                    " autocomplete='current-password'></label>"
                    "<button type='submit'>Authorize</button></form>")
            body = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_DELETE(self):
            if urllib.parse.urlsplit(self.path).path != "/mcp":
                return self.send_json(404, {"error": "not_found"})
            if not driver.authorized(self):
                return self.unauthorized()
            session = self.headers.get("Mcp-Session-Id")
            with driver.lock:
                driver.sessions.discard(session)
            return self.send_empty(204)

        def do_POST(self):
            path = urllib.parse.urlsplit(self.path).path
            try:
                raw = self.read_body()
            except ValueError:
                return self.send_json(413, {"error": "body_too_large"})
            if path.startswith("/oauth/") and not driver.rate_ok(self):
                return self.send_json(429, {"error": "rate_limited"})
            if path == "/oauth/register":
                return self.register(raw)
            if path == "/oauth/authorize":
                return self.authorize(raw)
            if path == "/oauth/token":
                return self.token(raw)
            if path == "/mcp":
                return self.mcp_post(raw)
            return self.send_json(404, {"error": "not_found"})

        def register(self, raw):
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                return self.send_json(400, {"error": "invalid_client_metadata"})
            redirects = data.get("redirect_uris") or []
            if not redirects:
                return self.send_json(400, {"error": "invalid_redirect_uri"})
            client_id = "client-" + secrets.token_urlsafe(18)
            with driver.lock:
                driver.clients[client_id] = {"redirect_uris": redirects}
            return self.send_json(201, {
                "client_id": client_id,
                "redirect_uris": redirects,
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            })

        def authorize(self, raw):
            form = {k: v[0] for k, v in
                    urllib.parse.parse_qs(raw.decode()).items()}
            client = driver.clients.get(form.get("client_id") or "")
            if client is None or form.get("redirect_uri") not in \
                    client["redirect_uris"]:
                return self.send_json(400, {"error": "invalid_request"})
            if not driver.password or not secrets.compare_digest(
                    form.get("password") or "", driver.password):
                return self.send_json(401, {"error": "access_denied"})
            if form.get("code_challenge_method") not in (None, "S256"):
                return self.send_json(400, {"error": "invalid_request"})
            code = secrets.token_urlsafe(32)
            with driver.lock:
                driver.codes[code] = {
                    "client_id": form["client_id"],
                    "redirect_uri": form["redirect_uri"],
                    "challenge": form.get("code_challenge") or "",
                    "expiry": time.time() + CODE_TTL,
                }
            query = {"code": code}
            if form.get("state"):
                query["state"] = form["state"]
            location = form["redirect_uri"] + (
                "&" if "?" in form["redirect_uri"] else "?") + \
                urllib.parse.urlencode(query)
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def issue(self):
            access = secrets.token_urlsafe(32)
            refresh = secrets.token_urlsafe(32)
            with driver.lock:
                driver.tokens[access] = time.time() + TOKEN_TTL
                driver.refresh[refresh] = time.time() + 30 * 86400
            return self.send_json(200, {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": TOKEN_TTL,
                "refresh_token": refresh,
                "scope": "mcp:read mcp:write",
            })

        def token(self, raw):
            form = {k: v[0] for k, v in
                    urllib.parse.parse_qs(raw.decode()).items()}
            grant = form.get("grant_type")
            if grant == "refresh_token":
                with driver.lock:
                    expiry = driver.refresh.pop(
                        form.get("refresh_token") or "", None)
                if not expiry or expiry <= time.time():
                    return self.send_json(400, {"error": "invalid_grant"})
                return self.issue()
            if grant != "authorization_code":
                return self.send_json(400, {"error": "unsupported_grant_type"})
            with driver.lock:
                record = driver.codes.pop(form.get("code") or "", None)
            if not record or record["expiry"] <= time.time() \
                    or record["client_id"] != form.get("client_id") \
                    or record["redirect_uri"] != form.get("redirect_uri"):
                return self.send_json(400, {"error": "invalid_grant"})
            verifier = form.get("code_verifier") or ""
            digest = b64url(hashlib.sha256(verifier.encode()).digest())
            if not record["challenge"] or not secrets.compare_digest(
                    digest, record["challenge"]):
                return self.send_json(400, {"error": "invalid_grant"})
            return self.issue()

        def policy_refusal(self, item):
            """Public-mode gate: named rooms only, no bare rootfs paths."""
            if item.get("method") != "tools/call":
                return None
            params = item.get("params") or {}
            name = params.get("name") or ""
            if name in driver.denied_tools:
                return "tool_not_available_on_public_endpoint: %s" % name
            if not driver.allowed_rooms:
                return None
            arguments = params.get("arguments") or {}
            if "rootfs" in arguments or "dir" in arguments:
                return ("bare_path_not_allowed_on_public_endpoint: "
                        "use a room alias")
            room = arguments.get("room")
            if room is not None and room not in driver.allowed_rooms:
                return "room_not_available_on_public_endpoint: %s" % room
            return None

        def mcp_post(self, raw):
            if not self.origin_ok():
                return self.send_json(403, {"error": "bad_origin"})
            if not driver.authorized(self):
                return self.unauthorized()
            try:
                payload = json.loads(raw or b"null")
            except ValueError:
                return self.send_json(400, {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "parse_error"}})
            items = payload if isinstance(payload, list) else [payload]
            responses = []
            session = self.headers.get("Mcp-Session-Id")
            for item in items:
                if not isinstance(item, dict):
                    continue
                refusal = self.policy_refusal(item)
                if refusal:
                    responses.append({
                        "jsonrpc": "2.0", "id": item.get("id"),
                        "result": {"content": [{"type": "text",
                                                 "text": refusal}],
                                   "isError": True}})
                    continue
                try:
                    response = driver.mcp.request(item)
                except Exception as exc:
                    return self.send_json(502, {
                        "jsonrpc": "2.0", "id": item.get("id"),
                        "error": {"code": -32603,
                                  "message": "driver_error: %s" % exc}})
                if response is None:
                    continue
                if item.get("method") == "initialize" and "result" in response:
                    asked = (item.get("params") or {}).get("protocolVersion")
                    if asked in HTTP_PROTOCOLS:
                        response["result"]["protocolVersion"] = asked
                    session = secrets.token_urlsafe(24)
                    with driver.lock:
                        driver.sessions.add(session)
                responses.append(response)
            if not responses:
                return self.send_empty(202)
            extra = {}
            if session:
                extra["Mcp-Session-Id"] = session
            return self.send_json(
                200, responses if isinstance(payload, list) else responses[0],
                extra)

    return Handler


def verify_gate_image(path):
    """Verify the static LNK gate image shipped beside this driver.

    The image is LNKS + version + payload length + payload + sha256[:16].
    The gate kernel in it decides routing and the auth gate for
    (route, auth, method); this driver mirrors that table in Python and
    refuses to start when the shipped image does not verify.
    """
    with open(path, "rb") as handle:
        image = handle.read()
    if image[:4] != b"LNKS" or image[4] != 1:
        return False
    if image[5] == 0x80:
        size = int.from_bytes(image[6:8], "little")
        head = 8
    else:
        size = image[5]
        head = 6
    if len(image) != head + size + 16:
        return False
    return hashlib.sha256(image[:-16]).digest()[:16] == image[-16:]


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generic Streamable HTTP driver for a stdio MCP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("command", nargs=argparse.REMAINDER,
                        help="stdio MCP server command, after --")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the stdio MCP server command after --")
    password = os.environ.get("LWRAP_HTTP_PASSWORD", "")
    if args.host not in ("127.0.0.1", "localhost", "::1") and not password:
        parser.error("LWRAP_HTTP_PASSWORD is required for a non-localhost bind")
    gate = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "mcp-http-gate.slnk")
    if os.path.exists(gate) and not verify_gate_image(gate):
        parser.error("mcp-http-gate.slnk failed verification")
    driver = Driver(
        command,
        os.environ.get("LWRAP_HTTP_PUBLIC_URL", ""),
        password,
        os.environ.get("LWRAP_HTTP_TOKEN", ""),
        allowed_rooms=[r for r in os.environ.get(
            "MCP_HTTP_ALLOWED_ROOMS", "").split(",") if r],
        denied_tools=[t for t in os.environ.get(
            "MCP_HTTP_DENY_TOOLS", "").split(",") if t])
    server = ThreadingHTTPServer((args.host, args.port), make_handler(driver))
    sys.stderr.write("mcp-http-driver: http://%s:%d/mcp -> %r\n"
                     % (args.host, args.port, command))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        driver.mcp.close()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
