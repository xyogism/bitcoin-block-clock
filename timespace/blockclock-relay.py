#!/usr/bin/env python3
"""blockclock-relay: receives block snapshots from the operator's node over a
private link and serves them publicly, read-only.

Two listeners in one asyncio process (python 3 standard library only):

  ingest  (default 127.0.0.1:8787, private network only, never behind Caddy)
            POST /ingest        bearer token (private link)
  public  (default 127.0.0.1:8788, Caddy proxies to it)
            GET /api/clock  /api/tip  /api/health  /api/stream (SSE)
            POST /api/ingest    ONLY with --public-ingest (decision 2, off by
                                default), HMAC-signed instead of bearer.

Everything stored or served is rebuilt from a whitelist of fields, so nothing
that is not on the list can ever be leaked. The relay never calls out, never
logs client addresses, and never prints the token.
"""
from __future__ import annotations

import argparse
import asyncio
import collections
import hashlib
import hmac
import ipaddress
import json
import math
import os
import random
import re
import signal
import sys
import time
from typing import Any

HALVING_INTERVAL = 210_000
DIFFICULTY_INTERVAL = 2016
MAX_BODY = 16 * 1024
HEAD_LIMIT = 16 * 1024
SOURCE_NOTE = (
    "This is real node data. Every figure is read from a Bitcoin full node "
    "run by the operator, not from a public API."
)
STATUS = {
    200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized",
    403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
    409: "Conflict", 411: "Length Required", 413: "Payload Too Large",
    422: "Unprocessable Entity", 429: "Too Many Requests",
    431: "Request Header Fields Too Large", 500: "Internal Server Error",
    503: "Service Unavailable",
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def log(msg: str) -> None:
    sys.stderr.write("%s\n" % msg)
    sys.stderr.flush()


class Reject(Exception):
    def __init__(self, status: int, msg: str, headers: dict[str, str] | None = None):
        super().__init__(msg)
        self.status, self.msg, self.headers = status, msg, headers or {}


# --------------------------------------------------------------------------
# Whitelist validation. Anything not listed here is dropped.
# --------------------------------------------------------------------------

def _num(v: Any, lo: float, hi: float, *, null: bool = False, integer: bool = False) -> Any:
    if v is None:
        if null:
            return None
        raise ValueError("missing number")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("not a number")
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError("not finite")
    if integer:
        if isinstance(v, float):
            if v != int(v):
                raise ValueError("not an integer")
            v = int(v)
    if not (lo <= v <= hi):
        raise ValueError("out of range")
    return v


def _obj(v: Any, null_ok: bool = False) -> dict:
    if v is None and null_ok:
        return {}
    if not isinstance(v, dict):
        raise ValueError("not an object")
    return v


def clean_snapshot(raw: Any, now: float) -> dict[str, Any]:
    """Return a sanitised snapshot or raise ValueError."""
    r = _obj(raw)
    if r.get("ok") is not True:
        raise ValueError("ok is not true")
    if r.get("chain") != "main":
        raise ValueError("chain is not main")
    h = r.get("hash")
    if not isinstance(h, str) or not HEX64.match(h):
        raise ValueError("bad hash")
    height = _num(r.get("height"), 1, 20_000_000, integer=True)
    t = _num(r.get("time"), 1_200_000_000, now + 7200, integer=True)
    fetched = _num(r.get("fetched_at"), 1_200_000_000, now + 300, integer=True)
    pct = _obj(r.get("feerate_percentiles_sat_vb"), True)
    est_raw = _obj(r.get("estimates_sat_vb"), True)
    est: dict[str, Any] = {}
    for name in ("next", "half_hour", "hour"):
        e = _obj(est_raw.get(name), True)
        est[name] = {
            "target": _num(e.get("target"), 1, 1008, null=True, integer=True),
            "sat_per_vB": _num(e.get("sat_per_vB"), 0, 1e7, null=True),
            "blocks": _num(e.get("blocks"), 0, 1008, null=True, integer=True),
        }
    mp = _obj(r.get("mempool"), True)
    epoch_start = height - (height % DIFFICULTY_INTERVAL)
    next_retarget = epoch_start + DIFFICULTY_INTERVAL
    done = height - epoch_start
    halving_h = ((height // HALVING_INTERVAL) + 1) * HALVING_INTERVAL
    return {
        "ok": True,
        "source": "bitcoind",
        "source_note": SOURCE_NOTE,
        "chain": "main",
        "synced": r.get("synced") is True,
        "verification_progress": _num(r.get("verification_progress"), 0, 1, null=True),
        "height": height,
        "hash": h,
        "hash_short": h[:8] + "\u2026" + h[-8:],
        "time": t,
        "mediantime": _num(r.get("mediantime"), 0, now + 7200, null=True, integer=True),
        "seconds_since_block": 0,  # recomputed whenever served
        "tx_count": _num(r.get("tx_count"), 0, 10_000_000, null=True, integer=True),
        "median_fee_sats": _num(r.get("median_fee_sats"), 0, 10**12, null=True),
        "avg_fee_sats": _num(r.get("avg_fee_sats"), 0, 10**12, null=True),
        "median_feerate_sat_vb": _num(r.get("median_feerate_sat_vb"), 0, 1e7, null=True),
        "feerate_percentiles_sat_vb": {
            k: _num(pct.get(k), 0, 1e7, null=True) for k in ("p10", "p25", "p50", "p75", "p90")
        },
        "subsidy_sats": _num(r.get("subsidy_sats"), 0, 10**10, null=True, integer=True),
        "estimates_sat_vb": est,
        "mempool": {
            "tx": _num(mp.get("tx"), 0, 10**8, null=True, integer=True),
            "vbytes": _num(mp.get("vbytes"), 0, 10**13, null=True, integer=True),
            "total_fee_btc": _num(mp.get("total_fee_btc"), 0, 21e6, null=True),
            "min_fee_sat_vb": _num(mp.get("min_fee_sat_vb"), 0, 1e7, null=True),
        },
        "difficulty": _num(r.get("difficulty"), 0, 1e20, null=True),
        # epoch and halving are derived from the height, never taken on trust
        "epoch": {
            "start_height": epoch_start,
            "next_height": next_retarget,
            "blocks_done": done,
            "blocks_total": DIFFICULTY_INTERVAL,
            "blocks_remaining": next_retarget - height,
            "progress": round(done / DIFFICULTY_INTERVAL, 6),
        },
        "halving": {
            "next_height": halving_h,
            "blocks_remaining": halving_h - height,
            "era": height // HALVING_INTERVAL,
        },
        "fetched_at": fetched,
    }


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

class Client:
    __slots__ = ("writer", "ip", "closed")

    def __init__(self, writer: asyncio.StreamWriter, ip: str):
        self.writer, self.ip, self.closed = writer, ip, False


class Relay:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.token = b""
        self.clock: dict[str, Any] | None = None
        self.last_push_at: float | None = None
        self.last_accept_mono = 0.0
        self._last_save = 0.0
        self.events: collections.deque[dict[str, Any]] = collections.deque(maxlen=32)
        self.clients: set[Client] = set()
        self.per_ip: collections.Counter[str] = collections.Counter()
        self.conns = {"public": 0, "ingest": 0}
        self.stats = collections.Counter()
        self.buckets: dict[str, list[float]] = {}  # ip -> [tokens, last refill (monotonic)]
        self._last_prune = time.monotonic()
        self.load_token()
        self.load_state()

    # ----- token + persistence
    def load_token(self) -> None:
        try:
            with open(self.a.token_file, "rb") as f:
                tok = f.read().strip()
        except OSError:
            raise SystemExit("config error: cannot read token file")
        if len(tok) < 16:
            raise SystemExit("config error: token file empty or shorter than 16 bytes")
        self.token = tok

    def load_state(self) -> None:
        p = self.a.state_file
        if not p:
            return
        try:
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            clock = clean_snapshot(d["clock"], time.time())
            lp = d.get("last_push_at")
            self.clock = clock
            self.last_push_at = float(lp) if isinstance(lp, (int, float)) and not isinstance(lp, bool) else None
        except (OSError, ValueError, KeyError, TypeError):
            self.clock, self.last_push_at = None, None

    def save_state(self) -> None:
        p = self.a.state_file
        if not p or self.clock is None:
            return
        tmp = p + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"clock": self.clock, "last_push_at": self.last_push_at}, f, separators=(",", ":"))
            os.replace(tmp, p)
        except OSError:
            self.stats["state_write_failed"] += 1

    # ----- per-address rate limit for the JSON endpoints (stock Caddy has no rate_limit module)
    def rate_limit(self, ip: str) -> int:
        """Token bucket, capacity = --rate-per-min, refilled evenly. Returns 0 if allowed,
        else the number of seconds to wait (for Retry-After)."""
        rate = self.a.rate_per_min
        if rate <= 0:
            return 0
        now = time.monotonic()
        if len(self.buckets) > 50000:
            self.buckets.clear()  # bounded memory under an address flood; worst case everyone gets a fresh bucket
        elif now - self._last_prune > 60:
            # an address idle for two minutes has a full bucket again, so forgetting it changes nothing
            self.buckets = {k: v for k, v in self.buckets.items() if now - v[1] < 120}
            self._last_prune = now
        b = self.buckets.get(ip)
        if b is None:
            b = self.buckets[ip] = [float(rate), now]
        b[0] = min(float(rate), b[0] + (now - b[1]) * rate / 60.0)
        b[1] = now
        if b[0] >= 1.0:
            b[0] -= 1.0
            return 0
        self.stats["rate_limited"] += 1
        return max(1, int(math.ceil((1.0 - b[0]) * 60.0 / rate)))

    # ----- derived views
    def age(self) -> float | None:
        return None if self.last_push_at is None else max(0.0, time.time() - self.last_push_at)

    def stale(self) -> bool:
        a = self.age()
        return a is None or a > self.a.stale_after

    def clock_payload(self) -> dict[str, Any] | None:
        if self.clock is None:
            return None
        now = time.time()
        d = dict(self.clock)
        d["seconds_since_block"] = max(0, int(now - d["time"]))
        d["relay"] = {
            "last_push_at": int(self.last_push_at) if self.last_push_at else None,
            "stale": self.stale(),
        }
        return d

    def event_for(self, reorg: bool = False) -> dict[str, Any]:
        c = self.clock
        assert c is not None
        return {"height": c["height"], "hash": c["hash"], "time": c["time"],
                "tx_count": c["tx_count"], "reorg": reorg}

    # ----- ingest
    def accept(self, raw: Any) -> str:
        now = time.time()
        try:
            new = clean_snapshot(raw, now)
        except ValueError as e:
            self.stats["ingest_rejected_schema"] += 1
            raise Reject(422, "rejected: %s" % e)
        cur = self.clock
        kind = "block"
        if cur is not None:
            if new["fetched_at"] < cur["fetched_at"]:
                self.stats["ingest_out_of_order"] += 1
                raise Reject(409, "out of order")
            if new["hash"] == cur["hash"]:
                kind = "refresh"
            elif new["height"] > cur["height"]:
                if new["time"] < cur["time"] - 7200:
                    raise Reject(422, "rejected: block time goes backwards")
                kind = "block"
            else:
                depth = cur["height"] - new["height"]
                if depth > self.a.max_reorg:
                    raise Reject(422, "rejected: height goes backwards")
                if new["time"] < cur["time"] - 7200 - 600 * depth:
                    raise Reject(422, "rejected: block time goes backwards")
                kind = "reorg"
        self.clock = new
        self.last_push_at = now
        self.stats["ingest_" + kind] += 1
        if kind in ("block", "reorg"):
            ev = self.event_for(reorg=(kind == "reorg"))
            self.events.append(ev)
            self.broadcast(ev)
            self.save_state()
            self._last_save = now
        elif now - self._last_save >= 300:
            self.save_state()
            self._last_save = now
        return kind

    def broadcast(self, ev: dict[str, Any]) -> None:
        data = sse_frame(ev)
        for c in list(self.clients):
            self.write_client(c, data)

    def write_client(self, c: Client, data: bytes) -> None:
        tr = c.writer.transport
        if c.closed or tr.is_closing() or tr.get_write_buffer_size() > 65536:
            self.drop(c)
            return
        try:
            c.writer.write(data)
        except Exception:
            self.drop(c)

    def drop(self, c: Client) -> None:
        if c in self.clients:
            self.clients.discard(c)
            self.per_ip[c.ip] -= 1
            if self.per_ip[c.ip] <= 0:
                del self.per_ip[c.ip]
        c.closed = True
        try:
            c.writer.close()
        except Exception:
            pass


def sse_frame(ev: dict[str, Any]) -> bytes:
    return ("event: block\nid: %d\ndata: %s\n\n" % (
        ev["height"], json.dumps(ev, separators=(",", ":")))).encode()


# --------------------------------------------------------------------------
# Minimal HTTP/1.1
# --------------------------------------------------------------------------

async def read_head(reader: asyncio.StreamReader):
    try:
        raw = await reader.readuntil(b"\r\n\r\n")
    except asyncio.LimitOverrunError:
        raise Reject(431, "header too large")
    except asyncio.IncompleteReadError:
        raise ConnectionError("closed")
    if len(raw) > HEAD_LIMIT:
        raise Reject(431, "header too large")
    lines = raw[:-4].decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
        raise Reject(400, "bad request line")
    method, target = parts[0], parts[1]
    if not target.startswith("/"):
        raise Reject(400, "bad target")
    headers: dict[str, str] = {}
    if len(lines) > 60:
        raise Reject(431, "too many headers")
    for ln in lines[1:]:
        k, sep, v = ln.partition(":")
        if not sep or not k or k != k.strip():
            raise Reject(400, "bad header")
        headers[k.lower()] = v.strip()
    return method, target, headers


def response(status: int, body: bytes = b"", ctype: str = "application/json; charset=utf-8",
             extra: dict[str, str] | None = None, head_only: bool = False, cors: bool = False) -> bytes:
    h = [
        "HTTP/1.1 %d %s" % (status, STATUS.get(status, "Status")),
        "Content-Type: " + ctype,
        "Content-Length: %d" % len(body),
        "Cache-Control: no-store",
        "X-Content-Type-Options: nosniff",
        "Connection: close",
    ]
    if cors:
        h.append("Access-Control-Allow-Origin: *")
    for k, v in (extra or {}).items():
        h.append("%s: %s" % (k, v))
    out = ("\r\n".join(h) + "\r\n\r\n").encode("latin-1")
    return out if head_only else out + body


def jbody(obj: Any) -> bytes:
    return json.dumps(obj, separators=(",", ":"), allow_nan=False).encode()


def client_ip(peer: Any, headers: dict[str, str], hdr: str) -> str:
    ip = peer[0] if peer else "?"
    if hdr and hdr in headers and ip in ("127.0.0.1", "::1"):
        last = headers[hdr].split(",")[-1].strip()
        try:
            ip = str(ipaddress.ip_address(last))
        except ValueError:
            pass
    try:
        a = ipaddress.ip_address(ip)
        if a.version == 6:
            return str(ipaddress.ip_network((a, 64), strict=False))
    except ValueError:
        pass
    return ip


async def send(writer: asyncio.StreamWriter, data: bytes) -> None:
    writer.write(data)
    await asyncio.wait_for(writer.drain(), 10)


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------

async def handle(relay: Relay, kind: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    cap = relay.a.max_conns if kind == "public" else 32
    if relay.conns[kind] >= cap:
        relay.stats["conn_refused"] += 1
        writer.close()
        return
    relay.conns[kind] += 1
    try:
        try:
            method, target, headers = await asyncio.wait_for(read_head(reader), 10)
            path = target.split("?", 1)[0]
            if kind == "ingest" or (path == "/api/ingest"):
                await ingest_route(relay, kind, method, path, headers, reader, writer)
            else:
                await public_route(relay, method, path, headers, reader, writer)
        except Reject as r:
            await send(writer, response(r.status, jbody({"ok": False, "error": r.msg}), extra=r.headers))
    except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError, OSError):
        pass
    except Exception:
        relay.stats["handler_error"] += 1
        try:
            await send(writer, response(500, jbody({"ok": False, "error": "internal error"})))
        except Exception:
            pass
    finally:
        relay.conns[kind] -= 1
        try:
            writer.close()
        except Exception:
            pass


def verify_ingest_auth(relay: Relay, kind: str, headers: dict[str, str], body: bytes | None) -> None:
    """kind 'ingest' = bearer token; public listener = HMAC signature."""
    if kind == "ingest":
        m = re.match(r"^Bearer (\S+)$", headers.get("authorization", ""))
        got = hashlib.sha256((m.group(1) if m else "").encode()).digest()
        want = hashlib.sha256(relay.token).digest()
        if not (hmac.compare_digest(got, want) and m):
            relay.stats["ingest_unauthorized"] += 1
            raise Reject(401, "unauthorized")
        return
    ts = headers.get("x-bc-timestamp", "")
    sig = headers.get("x-bc-signature", "")
    ok = False
    try:
        if abs(time.time() - int(ts)) <= 60 and body is not None:
            mac = hmac.new(relay.token, ts.encode() + b"." + body, hashlib.sha256).hexdigest()
            ok = hmac.compare_digest(mac, sig.lower())
    except ValueError:
        pass
    if not ok:
        relay.stats["ingest_unauthorized"] += 1
        raise Reject(401, "unauthorized")


async def ingest_route(relay: Relay, kind: str, method: str, path: str, headers: dict[str, str],
                       reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    want_path = "/ingest" if kind == "ingest" else "/api/ingest"
    if kind == "public" and not relay.a.public_ingest:
        raise Reject(404, "not found")
    if path != want_path:
        raise Reject(404, "not found")
    if method != "POST":
        raise Reject(405, "method not allowed", {"Allow": "POST"})
    if "transfer-encoding" in headers:
        raise Reject(400, "chunked bodies not accepted")
    if kind == "ingest":
        verify_ingest_auth(relay, kind, headers, None)  # cheap check before reading a body
    cl = headers.get("content-length")
    if cl is None:
        raise Reject(411, "length required")
    try:
        n = int(cl)
    except ValueError:
        raise Reject(400, "bad content-length")
    if n < 0 or n > MAX_BODY:
        raise Reject(413, "body too large")
    body = await asyncio.wait_for(reader.readexactly(n), 10)
    if kind == "public":
        verify_ingest_auth(relay, kind, headers, body)
    mono = time.monotonic()
    if mono - relay.last_accept_mono < relay.a.min_push_interval:
        relay.stats["ingest_rate_limited"] += 1
        raise Reject(429, "too many pushes", {"Retry-After": "1"})
    try:
        raw = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise Reject(400, "bad json")
    res = relay.accept(raw)
    relay.last_accept_mono = mono
    await send(writer, response(200, jbody({"ok": True, "kind": res})))


async def public_route(relay: Relay, method: str, path: str, headers: dict[str, str],
                       reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    if path.endswith("/") and len(path) > 1:
        path = path.rstrip("/")
    routes = ("/api/clock", "/api/tip", "/api/health", "/api/stream")
    if path not in routes:
        raise Reject(404, "not found")
    if method not in ("GET", "HEAD", "OPTIONS"):
        raise Reject(405, "method not allowed", {"Allow": "GET, HEAD, OPTIONS"})
    # a read-only API takes no request body at all
    if "transfer-encoding" in headers:
        raise Reject(400, "request bodies are not accepted")
    cl = headers.get("content-length")
    if cl is not None:
        if not cl.isdigit():
            raise Reject(400, "bad content-length")
        if int(cl) > 0:
            raise Reject(400, "request bodies are not accepted")
    if method == "OPTIONS":
        await send(writer, response(204, b"", extra={
            "Allow": "GET, HEAD, OPTIONS", "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
            "Access-Control-Allow-Headers": "Last-Event-ID, Accept"}))
        return None
    head_only = method == "HEAD"
    ip = client_ip(writer.get_extra_info("peername"), headers, relay.a.ip_header.lower())
    if path != "/api/stream":
        wait = relay.rate_limit(ip)
        if wait:
            raise Reject(429, "rate limit: about %d requests a minute per address" % relay.a.rate_per_min,
                         {"Retry-After": str(wait), "Access-Control-Allow-Origin": "*"})
    if path == "/api/clock":
        d = relay.clock_payload()
        if d is None:
            await send(writer, response(503, jbody({
                "ok": False, "source": "bitcoind",
                "error": "The feed has not reported yet. The clock is paused.",
                "relay": {"last_push_at": None, "stale": True}}), head_only=head_only, cors=True))
        else:
            await send(writer, response(200, jbody(d), head_only=head_only, cors=True))
        return None
    if path == "/api/tip":
        c = relay.clock
        if c is None:
            await send(writer, response(503, jbody({"ok": False, "error": "no data yet"}), head_only=head_only, cors=True))
        else:
            await send(writer, response(200, jbody({"height": c["height"], "hash": c["hash"], "time": c["time"]}),
                                        head_only=head_only, cors=True))
        return None
    if path == "/api/health":
        # up/down and the block height only: nothing else about the service is exposed
        ok = not relay.stale()
        await send(writer, response(200 if ok else 503, jbody({
            "ok": ok, "height": relay.clock["height"] if relay.clock else None}), head_only=head_only, cors=True))
        return None
    # /api/stream
    if len(relay.clients) >= relay.a.max_streams:
        relay.stats["stream_refused_total"] += 1
        raise Reject(503, "too many listeners", {"Retry-After": "30"})
    if relay.per_ip[ip] >= relay.a.max_streams_per_ip:
        relay.stats["stream_refused_ip"] += 1
        raise Reject(429, "too many streams from this address", {"Retry-After": "30"})
    if head_only:
        await send(writer, response(200, b"", ctype="text/event-stream", head_only=True, cors=True))
        return None
    c = Client(writer, ip)
    relay.clients.add(c)
    relay.per_ip[ip] += 1
    try:
        writer.write(("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-store\r\n"
                      "X-Accel-Buffering: no\r\nX-Content-Type-Options: nosniff\r\n"
                      "Access-Control-Allow-Origin: *\r\nConnection: close\r\n\r\nretry: 5000\n\n").encode())
        # initial / replay events
        first: list[dict[str, Any]] = []
        cur = relay.clock
        last_id = headers.get("last-event-id", "").strip()
        if cur is not None:
            if last_id.isdigit():
                lid = int(last_id)
                first = [e for e in relay.events if e["height"] > lid]
                if not first and cur["height"] > lid:
                    first = [relay.event_for()]
            else:
                tail = relay.events[-1] if relay.events and relay.events[-1]["hash"] == cur["hash"] else None
                first = [tail or relay.event_for()]
        for ev in first:
            writer.write(sse_frame(ev))
        await asyncio.wait_for(writer.drain(), 10)
        # maximum lifetime: close cleanly after --max-stream-lifetime (a little earlier, randomly, so that
        # clients do not all come back at once); EventSource reconnects by itself with Last-Event-ID
        life = relay.a.max_stream_lifetime
        deadline = time.monotonic() + (life * random.uniform(0.9, 1.0) if life > 0 else 10**9)
        while not c.closed:
            left = deadline - time.monotonic()
            if left <= 0:
                relay.stats["stream_lifetime_closed"] += 1
                relay.write_client(c, b"retry: 5000\n\n")
                break
            try:
                data = await asyncio.wait_for(reader.read(1024), min(relay.a.heartbeat, left))
            except asyncio.TimeoutError:
                if deadline - time.monotonic() > 0:
                    relay.write_client(c, b": hb\n\n")
                continue
            if not data:
                break
    finally:
        relay.drop(c)
    return None


# --------------------------------------------------------------------------

async def main_async(a: argparse.Namespace) -> int:
    relay = Relay(a)
    servers = []
    try:
        servers.append(await asyncio.start_server(
            lambda r, w: handle(relay, "public", r, w), a.public_host, a.public_port,
            limit=HEAD_LIMIT, backlog=256, reuse_address=True))
        if not a.no_tailnet_ingest:
            servers.append(await asyncio.start_server(
                lambda r, w: handle(relay, "ingest", r, w), a.ingest_host, a.ingest_port,
                limit=HEAD_LIMIT, backlog=32, reuse_address=True))
    except OSError as e:
        log("cannot bind: %s" % e.strerror)
        return 1
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    loop.add_signal_handler(signal.SIGINT, stop.set)

    def reload() -> None:
        try:
            relay.load_token()
            log("token reloaded")
        except SystemExit as e:
            log("token reload failed, keeping old token: %s" % e)
    loop.add_signal_handler(signal.SIGHUP, reload)
    log("blockclock-relay up: public %s:%d, ingest %s" % (
        a.public_host, a.public_port,
        "off" if a.no_tailnet_ingest else "%s:%d" % (a.ingest_host, a.ingest_port))
        + (", public-ingest ON" if a.public_ingest else ""))

    async def report() -> None:  # counts only, never addresses
        while True:
            await asyncio.sleep(600)
            log("stats streams=%d %s" % (len(relay.clients), dict(relay.stats)))
    rep = asyncio.create_task(report())
    await stop.wait()
    rep.cancel()
    for s in servers:
        s.close()
    for c in list(relay.clients):
        relay.drop(c)
    relay.save_state()
    return 0


def parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="public read-only block clock relay")
    p.add_argument("--ingest-host", default="127.0.0.1", help="private-network address for pushes")
    p.add_argument("--ingest-port", type=int, default=8787)
    p.add_argument("--no-tailnet-ingest", action="store_true", help="do not open the private ingest listener")
    p.add_argument("--public-host", default="127.0.0.1")
    p.add_argument("--public-port", type=int, default=8788)
    p.add_argument("--public-ingest", action="store_true",
                   help="DECISION 2 alt: also accept HMAC-signed pushes at /api/ingest on the public listener")
    p.add_argument("--token-file", default="/etc/blockclock/ingest.token")
    p.add_argument("--state-file", default="/var/lib/blockclock/state.json")
    p.add_argument("--stale-after", type=int, default=1800, help="seconds without a push before the feed counts as paused")
    p.add_argument("--max-streams", type=int, default=200)
    p.add_argument("--max-streams-per-ip", type=int, default=2)
    p.add_argument("--max-conns", type=int, default=600)
    p.add_argument("--min-push-interval", type=float, default=1.0)
    p.add_argument("--max-reorg", type=int, default=10)
    p.add_argument("--heartbeat", type=float, default=25.0)
    p.add_argument("--max-stream-lifetime", type=float, default=3600.0, help="seconds an SSE stream may stay open (0 = unlimited)")
    p.add_argument("--rate-per-min", type=int, default=60, help="requests per minute per address for /api/clock, /api/tip, /api/health (0 = off)")
    p.add_argument("--ip-header", default="X-Forwarded-For")
    a = p.parse_args()
    if a.public_host not in ("127.0.0.1", "::1", "localhost"):
        raise SystemExit("config error: the public listener must stay on loopback (Caddy is the front door)")
    if a.ingest_port == a.public_port and a.ingest_host == a.public_host:
        raise SystemExit("config error: ingest and public listeners need different ports")
    return a


def main() -> int:
    a = parse()
    try:
        return asyncio.run(main_async(a))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
