"""
RemoteDesk relay server.

Both computers connect OUT to this server (so no fixed IP / port forwarding
is needed on either side). The server only matches a viewer with a host by
ID and forwards bytes between them. Passwords never reach the server - the
host verifies them itself with a challenge/response.

Run:  python relay.py            (listens on $PORT or 8765)
"""
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import time
from collections import defaultdict

import re
import urllib.request
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosed
from websockets.http11 import Response

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("relay")

MAX_MSG = 8 * 1024 * 1024          # max single message (a JPEG frame)
CONNECT_LIMIT = 20                 # connect attempts per IP per minute


# ---- accounts: people register by themselves with a one-time code sent by email.
# The relay passes the messages on to the account service, so on filtered
# networks only the relay's own address has to be reachable.
ACCOUNT_URL = os.environ.get(
    "ACCOUNT_URL", "https://anghaickxsvaaolyhrfn.supabase.co/functions/v1/remotedesk-auth")
# "1" = only registered computers may connect. Turn on after every installed
# copy has been updated and registered - older versions cannot register.
REQUIRE_ACCOUNT = os.environ.get("REQUIRE_ACCOUNT", "") == "1"
TOKEN_RE = re.compile(r"[0-9a-f]{64}")
_account_ok: dict[str, float] = {}         # token -> time it was last confirmed


def _account_post(body):
    req = urllib.request.Request(ACCOUNT_URL, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read(20000))


async def account_allowed(token):
    if not REQUIRE_ACCOUNT:
        return True
    if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
        return False
    if time.time() - _account_ok.get(token, 0) < 600:
        return True
    try:
        ok = (await asyncio.to_thread(_account_post, {"action": "check", "token": token})).get("ok") is True
    except Exception as e:                 # service down: do not cut off everybody
        log.warning("account check unavailable: %r", e)
        return True
    if ok:
        if len(_account_ok) > 20000:
            _account_ok.clear()
        _account_ok[token] = time.time()
    else:
        _account_ok.pop(token, None)
    return ok


async def handle_account(ws, m):
    """First message {"type": "account", "action": "start" | "verify", ...}."""
    if rate_limited("account:" + client_ip(ws)):
        await send_json(ws, type="account", ok=False, error="rate")
        return
    action = m.get("action")
    if action not in ("start", "verify"):
        await send_json(ws, type="error", message="bad hello")
        return
    body = {k: str(m.get(k, ""))[:200] for k in ("email", "code", "device", "source")}
    try:
        r = await asyncio.to_thread(_account_post, {**body, "action": action})
    except Exception as e:
        log.warning("account service failed: %r", e)
        r = {"ok": False, "error": "server"}
    await send_json(ws, type="account", **{k: r[k] for k in ("ok", "error", "token", "email") if k in r})


class Host:
    def __init__(self, ws, host_id):
        self.ws = ws
        self.id = host_id
        self.viewer = None          # websocket of the paired viewer


hosts: dict[str, Host] = {}

# ---- diagnostics: last events per ID (no content, only connect/disconnect info)
from collections import deque
events: dict[str, deque] = defaultdict(lambda: deque(maxlen=40))
replaced: dict[str, list] = defaultdict(list)


def who_closed(ws):
    """Describe how a connection ended."""
    try:
        pr = ws.protocol
        rcvd, sent, rcvd_first = pr.close_rcvd, pr.close_sent, pr.close_rcvd_then_sent
    except Exception:
        rcvd = sent = rcvd_first = None
    if rcvd is not None and (sent is None or rcvd_first):
        side = "remote closed"
    elif sent is not None:
        side = "relay closed"
    else:
        side = "connection dropped (no close frame)"
    code = getattr(ws, "close_code", None)
    reason = getattr(ws, "close_reason", "") or ""
    return f"{side} code={code} {reason}".strip()


def record(host_id, what):
    events[host_id].append((time.time(), what))

# ID ownership: id -> sha256(secret). The first computer that registers an ID
# owns it; nobody else can take it over later (prevents ID hijacking).
OWNERS_FILE = os.environ.get("OWNERS_FILE", "owners.json")
try:
    with open(OWNERS_FILE) as f:
        owners: dict[str, str] = json.load(f)
except (OSError, ValueError):
    owners = {}


def save_owners():
    try:
        tmp = OWNERS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(owners, f)
        os.replace(tmp, OWNERS_FILE)
    except OSError as e:
        log.warning("cannot save owners file: %s", e)
attempts: dict[str, list[float]] = defaultdict(list)


def client_ip(ws):
    fwd = ws.request.headers.get("X-Forwarded-For") if ws.request else None
    if fwd:
        return fwd.split(",")[0].strip()
    return ws.remote_address[0] if ws.remote_address else "?"


def rate_limited(ip):
    now = time.time()
    attempts[ip] = [t for t in attempts[ip] if now - t < 60]
    attempts[ip].append(now)
    return len(attempts[ip]) > CONNECT_LIMIT


async def send_json(ws, **msg):
    try:
        await ws.send(json.dumps(msg))
    except ConnectionClosed:
        pass


async def pipe(src, dst):
    """Forward every message from src to dst until src closes."""
    async for msg in src:
        try:
            await dst.send(msg)
        except ConnectionClosed:
            break


async def handle_host(ws, host_id, secret):
    if not (host_id.isdigit() and len(host_id) == 9) or len(secret) < 32:
        await send_json(ws, type="error", message="invalid id")
        return
    digest = hashlib.sha256(secret.encode()).hexdigest()
    if host_id not in owners:
        owners[host_id] = digest
        save_owners()
    elif owners[host_id] != digest:
        await send_json(ws, type="error", code="id_taken", message="id taken")
        return
    old = hosts.get(host_id)
    if old is not None:
        # Same ID re-registering. Normally a reconnect after a network drop
        # (the old socket is dead) -> replace it. But if it keeps happening,
        # two copies of the program are running on that computer and would
        # kick each other forever - keep the existing one, refuse the newcomer.
        now = time.time()
        flaps = [t for t in replaced[host_id] if now - t < 120]
        replaced[host_id] = flaps
        if len(flaps) >= 3:
            record(host_id, f"duplicate host refused (from {client_ip(ws)})")
            await send_json(ws, type="error", code="duplicate",
                            message="this ID is already connected from another running copy")
            return
        flaps.append(now)
        record(host_id, f"host replaced by a new connection from {client_ip(ws)}")
        await old.ws.close()
    host = Host(ws, host_id)
    hosts[host_id] = host
    log.info("host %s online (%s)", host_id, client_ip(ws))
    record(host_id, f"host online from {client_ip(ws)}")
    await send_json(ws, type="registered", id=host_id)
    try:
        async for msg in ws:
            if host.viewer is not None:
                try:
                    await host.viewer.send(msg)
                except ConnectionClosed:
                    pass
            # messages with no viewer attached (keep-alives) are dropped
    finally:
        if hosts.get(host_id) is host:
            del hosts[host_id]
        if host.viewer is not None:
            await host.viewer.close()
        log.info("host %s offline", host_id)
        record(host_id, "host offline: " + who_closed(ws))


async def handle_viewer(ws, target_id):
    ip = client_ip(ws)
    if rate_limited(ip):
        await send_json(ws, type="error", code="rate", message="too many attempts, wait a minute")
        return
    host = hosts.get(target_id)
    if host is None:
        await send_json(ws, type="error", code="offline", message="remote computer is offline or ID is wrong")
        return
    if host.viewer is not None:
        await send_json(ws, type="error", code="busy", message="remote computer is busy with another session")
        return
    host.viewer = ws
    log.info("viewer %s -> host %s", ip, target_id)
    record(target_id, f"viewer joined from {ip}")
    started = time.time()
    await send_json(ws, type="connected")
    await send_json(host.ws, type="peer_joined", ip=ip)
    try:
        await pipe(ws, host.ws)
    finally:
        if host.viewer is ws:
            host.viewer = None
            await send_json(host.ws, type="peer_left")
        log.info("viewer %s left host %s", ip, target_id)
        record(target_id, f"viewer left after {time.time() - started:.0f}s: " + who_closed(ws))


async def handler(ws):
    try:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        kind = first.get("type")
        if kind == "account":
            await handle_account(ws, first)
        elif kind in ("register", "connect") and not await account_allowed(first.get("account")):
            await send_json(ws, type="error", code="account_required",
                            message="registration required")
        elif kind == "register":
            await handle_host(ws, str(first.get("id", "")), str(first.get("secret", "")))
        elif kind == "connect":
            await handle_viewer(ws, str(first.get("id", "")))
        else:
            await send_json(ws, type="error", message="bad hello")
    except (asyncio.TimeoutError, ValueError, AttributeError, ConnectionClosed):
        pass


WEB_DIR = Path(__file__).resolve().parent / "web"
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".json": "application/manifest+json", ".png": "image/png",
                 ".svg": "image/svg+xml", ".css": "text/css; charset=utf-8"}


# The diagnostics page shows IP addresses, so it is off unless DIAG_PASSWORD is
# set, and then asks for it (any user name).
DIAG_PASSWORD = os.environ.get("DIAG_PASSWORD", "")


def diag_allowed(request):
    try:
        scheme, _, value = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        given = base64.b64decode(value, validate=True).partition(b":")[2]
    except ValueError:
        return False
    return bool(DIAG_PASSWORD) and hmac.compare_digest(given, DIAG_PASSWORD.encode())


def static_response(status, body, ctype):
    headers = Headers([
        ("Content-Type", ctype),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-cache"),
        ("X-Content-Type-Options", "nosniff"),
        ("Referrer-Policy", "no-referrer"),
        ("Content-Security-Policy",
         "default-src 'self'; connect-src 'self' ws: wss:; img-src 'self' blob: data:; "
         "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"),
    ])
    return Response(status, "OK" if status == 200 else "Not Found", headers, body)


async def http_handler(connection, request):
    """Plain HTTP GET -> serve the mobile web app (and health checks).
    WebSocket upgrades fall through to the relay handler."""
    if request.headers.get("Upgrade", "").lower() == "websocket":
        return None
    path = request.path.split("?", 1)[0]
    if path in ("/", ""):
        path = "/index.html"
    if path.startswith("/diag/") and DIAG_PASSWORD:
        if not diag_allowed(request):
            return Response(401, "Unauthorized", Headers([
                ("WWW-Authenticate", 'Basic realm="diag"'), ("Content-Length", "0")]), b"")
        hid = path[6:]
        now = time.time()
        lines = [f"-{now - t:6.0f}s  {w}" for t, w in events.get(hid, [])] or ["no events"]
        state = "online" if hid in hosts else "offline"
        busy = " (in a session)" if hid in hosts and hosts[hid].viewer is not None else ""
        body = f"host {hid}: {state}{busy}\n\n" + "\n".join(lines) + "\n"
        return static_response(200, body.encode(), "text/plain; charset=utf-8")
    if path == "/health":
        return static_response(200, b"RemoteDesk relay OK\n", "text/plain")
    f = (WEB_DIR / path.lstrip("/")).resolve()
    if WEB_DIR in f.parents and f.is_file():
        return static_response(200, f.read_bytes(),
                               CONTENT_TYPES.get(f.suffix, "application/octet-stream"))
    return static_response(404, b"not found", "text/plain")


async def main():
    port = int(os.environ.get("PORT", 8765))
    async with serve(handler, "0.0.0.0", port, max_size=MAX_MSG,
                     ping_interval=20, ping_timeout=40,
                     process_request=http_handler):
        log.info("relay listening on port %d", port)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
