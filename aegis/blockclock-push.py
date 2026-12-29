#!/usr/bin/env python3
"""blockclock-push: watches the local Bitcoin node and pushes snapshots to the
public relay. Outbound connections only; nothing here listens for the public.

  * new block  -> snapshot is built and POSTed straight away
  * every --refresh seconds -> snapshot is refreshed (mempool, fees) and POSTed
  * optional   -> one ntfy message per new block (never on a reorg)

Reads the node only through bitcoin-cli (which finds its own cookie; this
program never opens it). Never prints tokens, never logs RPC output, only
counts and block heights (public data).

Block detection (decision 4), --detect:
  waitfornewblock  long-poll RPC, no bitcoind change (default, recommended)
  poll             getbestblockhash every --poll-interval seconds
  blocknotify      bitcoind runs `blockclock-push.py --kick ...` on each
                   block; needs a bitcoind restart to add blocknotify=
Python 3 standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import random
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

HALVING_INTERVAL = 210_000
DIFFICULTY_INTERVAL = 2016
BITCOIN_CLI = os.environ.get("BLOCKCLOCK_BITCOIN_CLI", "bitcoin-cli")
RPC_CONNECT = os.environ.get("BLOCKCLOCK_RPC_CONNECT", "127.0.0.1")
RPC_PORT = os.environ.get("BLOCKCLOCK_RPC_PORT", "8332")
CLI_TIMEOUT = 15
_stop = False


def log(msg: str) -> None:
    sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S", time.gmtime()), msg))
    sys.stderr.flush()


class NodeError(RuntimeError):
    pass


def _cli(method: str, *args: str, timeout: float = CLI_TIMEOUT, rpc_timeout: int = 10) -> Any:
    """Run bitcoin-cli. Raw stderr/stdout is never logged."""
    cmd = [BITCOIN_CLI, "-rpcconnect=" + RPC_CONNECT, "-rpcport=" + RPC_PORT,
           "-rpcclienttimeout=%d" % rpc_timeout, method, *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise NodeError("bitcoin-cli is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise NodeError("bitcoin-cli timed out") from exc
    if proc.returncode != 0:
        raise NodeError("bitcoin-cli failed")
    text = proc.stdout.strip()
    if not text:
        raise NodeError("bitcoin-cli returned no data")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _sat_vb(rate: float | None) -> float | None:
    return None if rate is None else round(float(rate) * 1e8 / 1000.0, 3)


def _estimate(target: int) -> dict[str, Any]:
    raw = _cli("estimatesmartfee", str(target))
    if not isinstance(raw, dict):
        return {"target": target, "sat_per_vB": None, "blocks": None}
    return {"target": target, "sat_per_vB": _sat_vb(raw.get("feerate")), "blocks": raw.get("blocks")}


def snapshot() -> dict[str, Any]:
    """Same JSON contract as the original blockclock-api.py (API.md). The relay
    keeps only a whitelist of these fields and recomputes epoch/halving."""
    chain = _cli("getblockchaininfo")
    mempool = _cli("getmempoolinfo")
    height = int(chain["blocks"])
    tip = _cli("getblockstats", str(height))
    estimates = {"next": _estimate(1), "half_hour": _estimate(3), "hour": _estimate(6)}
    tip_hash = str(tip.get("blockhash") or chain.get("bestblockhash") or "")
    pc = tip.get("feerate_percentiles") or [None] * 5
    now = time.time()
    tip_time = int(tip.get("time") or chain.get("time") or 0)
    epoch_start = height - (height % DIFFICULTY_INTERVAL)
    next_retarget = epoch_start + DIFFICULTY_INTERVAL
    halving_height = ((height // HALVING_INTERVAL) + 1) * HALVING_INTERVAL
    return {
        "ok": True, "source": "bitcoind",
        "chain": chain.get("chain"),
        "synced": (not chain.get("initialblockdownload", True))
        and float(chain.get("verificationprogress") or 0) >= 0.9999,
        "verification_progress": chain.get("verificationprogress"),
        "height": height, "hash": tip_hash, "time": tip_time,
        "mediantime": tip.get("mediantime"),
        "seconds_since_block": max(0, int(now - tip_time)) if tip_time else None,
        "tx_count": tip.get("txs"),
        "median_fee_sats": tip.get("medianfee"), "avg_fee_sats": tip.get("avgfee"),
        "median_feerate_sat_vb": pc[2] if len(pc) > 2 else None,
        "feerate_percentiles_sat_vb": {k: (pc[i] if len(pc) > i else None)
                                       for i, k in enumerate(("p10", "p25", "p50", "p75", "p90"))},
        "subsidy_sats": tip.get("subsidy"),
        "estimates_sat_vb": estimates,
        "mempool": {"tx": mempool.get("size"), "vbytes": mempool.get("bytes"),
                    "total_fee_btc": mempool.get("total_fee"),
                    "min_fee_sat_vb": _sat_vb(mempool.get("mempoolminfee"))},
        "difficulty": chain.get("difficulty"),
        "epoch": {"start_height": epoch_start, "next_height": next_retarget,
                  "blocks_done": height - epoch_start, "blocks_total": DIFFICULTY_INTERVAL,
                  "blocks_remaining": next_retarget - height,
                  "progress": round((height - epoch_start) / DIFFICULTY_INTERVAL, 6)},
        "halving": {"next_height": halving_height, "blocks_remaining": halving_height - height,
                    "era": height // HALVING_INTERVAL},
        "fetched_at": int(now),
    }


# ---------------------------------------------------------------- config

def read_secret(path: str, what: str) -> bytes:
    try:
        with open(path, "rb") as f:
            tok = f.read().strip()
    except OSError:
        raise SystemExit("config error: cannot read %s file" % what)
    if len(tok) < 16:
        raise SystemExit("config error: %s file empty or too short" % what)
    return tok


# https egress pin: the bearer tokens may only be sent to these hosts (plus --allow-host).
ALLOWED_HTTPS = {"--url": {"btc.example.com"}, "--ntfy-url": {"ntfy.example.com"}}
EXTRA_HOSTS: set[str] = set()


def check_url(url: str, what: str) -> None:
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise SystemExit("config error: %s must be an http(s) URL" % what)
    if u.username or u.password:
        raise SystemExit("config error: %s must not contain credentials" % what)
    if u.scheme == "https":
        host = u.hostname.lower()
        if host not in ALLOWED_HTTPS.get(what, set()) | EXTRA_HOSTS:
            raise SystemExit("config error: %s host is not on the https allowlist (%s); use --allow-host to add one deliberately"
                             % (what, ", ".join(sorted(ALLOWED_HTTPS.get(what, set()) | EXTRA_HOSTS))))
    if u.scheme == "http":
        # plain http is only allowed on the private network or loopback
        try:
            ip = ipaddress.ip_address(u.hostname)
            ok = ip.is_loopback or ip in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            ok = False
        if not ok:
            raise SystemExit("config error: %s uses http:// outside the private network; use https://" % what)


def parse() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="push block snapshots to the public relay")
    p.add_argument("--url", help="relay ingest URL, e.g. http://127.0.0.1:8787/ingest")
    p.add_argument("--token-file")
    p.add_argument("--auth", choices=("bearer", "hmac"), default="bearer",
                   help="bearer for the private link (default); hmac for a public HTTPS push (decision 2 alt)")
    p.add_argument("--detect", choices=("waitfornewblock", "poll", "blocknotify"), default="waitfornewblock")
    p.add_argument("--refresh", type=float, default=30.0, help="seconds between refresh pushes")
    p.add_argument("--poll-interval", type=float, default=5.0)
    p.add_argument("--kick-socket", default=os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "blockclock-kick.sock"),
                   help="unix socket for --detect blocknotify")
    p.add_argument("--kick-socket-mode", default="600", help="octal mode of the kick socket (so bitcoind's user can write it)")
    p.add_argument("--kick", action="store_true", help="tell a running push service a block arrived, then exit")
    p.add_argument("--once", action="store_true", help="build one snapshot, push it, exit")
    p.add_argument("--allow-host", action="append", default=[], metavar="HOST",
                   help="extra https host that may receive tokens (default allowlist: btc.example.com for --url, ntfy.example.com for --ntfy-url)")
    p.add_argument("--ntfy-url", help="ntfy topic URL for one message per new block (optional)")
    p.add_argument("--ntfy-token-file")
    a = p.parse_args()
    if a.refresh < 5 or a.poll_interval < 1:
        raise SystemExit("config error: --refresh must be >= 5 and --poll-interval >= 1")
    if a.kick:
        return a
    if not a.url or not a.token_file:
        raise SystemExit("config error: --url and --token-file are required")
    EXTRA_HOSTS.update(h.lower() for h in a.allow_host)
    check_url(a.url, "--url")
    a.token = read_secret(a.token_file, "token")
    a.ntfy_token = None
    if a.ntfy_url:
        check_url(a.ntfy_url, "--ntfy-url")
        if a.ntfy_token_file:
            a.ntfy_token = read_secret(a.ntfy_token_file, "ntfy token")
    elif a.ntfy_token_file:
        raise SystemExit("config error: --ntfy-token-file given without --ntfy-url")
    return a


# ---------------------------------------------------------------- network

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would replay the request (with the Authorization header) elsewhere."""
    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


# no environment proxies either: a token must go straight to the allowlisted host
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


class PushError(Exception):
    def __init__(self, msg: str, retry_after: float = 0.0):
        super().__init__(msg)
        self.retry_after = retry_after


def push(a: argparse.Namespace, snap: dict[str, Any]) -> str:
    body = json.dumps(snap, separators=(",", ":")).encode()
    hdr = {"Content-Type": "application/json", "User-Agent": "blockclock-push/1"}
    if a.auth == "bearer":
        hdr["Authorization"] = "Bearer " + a.token.decode()
    else:
        ts = str(int(time.time()))
        hdr["X-BC-Timestamp"] = ts
        hdr["X-BC-Signature"] = hmac.new(a.token, ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    req = urllib.request.Request(a.url, data=body, headers=hdr, method="POST")
    try:
        with _OPENER.open(req, timeout=10) as r:
            return str(json.loads(r.read(4096) or b"{}").get("kind", "ok"))
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise PushError("relay answered with a redirect (refused, token not forwarded)")
        if e.code == 429:
            raise PushError("rate limited", 1.5)
        if e.code == 409:
            raise PushError("relay says out of order", 0.0)
        raise PushError("relay answered HTTP %d" % e.code)
    except (urllib.error.URLError, OSError, ValueError):
        raise PushError("relay unreachable")


def ntfy(a: argparse.Namespace, snap: dict[str, Any]) -> None:
    if not a.ntfy_url:
        return
    msg = "Block {:,}, {} tx".format(snap["height"], "{:,}".format(snap["tx_count"]) if snap.get("tx_count") is not None else "?")
    hdr = {"Title": "New Bitcoin block", "Tags": "bitcoin", "User-Agent": "blockclock-push/1"}
    if a.ntfy_token:
        hdr["Authorization"] = "Bearer " + a.ntfy_token.decode()
    try:
        _OPENER.open(urllib.request.Request(a.ntfy_url, data=msg.encode(), headers=hdr, method="POST"), timeout=10).close()
    except Exception:
        log("ntfy publish failed (continuing)")


# ---------------------------------------------------------------- detection

def sleep_interruptible(sec: float) -> None:
    end = time.monotonic() + sec
    while not _stop and time.monotonic() < end:
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))


class Waiter:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.tip: str | None = None
        self.wait_ok = True  # flips to False if waitfornewblock keeps failing
        self.sock: socket.socket | None = None
        if a.detect == "blocknotify":
            path = a.kick_socket
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self.sock.bind(path)
            os.chmod(path, int(a.kick_socket_mode, 8))

    def wait(self, max_wait: float) -> None:
        """Return when a new block may have arrived or max_wait passed."""
        a = self.a
        max_wait = max(1.0, max_wait)
        if a.detect == "blocknotify" and self.sock:
            self.sock.settimeout(max_wait)
            try:
                self.sock.recv(64)
            except (socket.timeout, OSError):
                pass
            return
        if a.detect == "waitfornewblock" and self.wait_ok:
            ms = int(min(max_wait, 60) * 1000)
            args = [str(ms)] + ([self.tip] if self.tip else [])
            try:
                _cli("waitfornewblock", *args, timeout=max_wait + 20, rpc_timeout=int(max_wait) + 15)
                return
            except NodeError:
                if self.tip:  # maybe this version rejects the tip argument; try plain once
                    try:
                        _cli("waitfornewblock", str(ms), timeout=max_wait + 20, rpc_timeout=int(max_wait) + 15)
                        return
                    except NodeError:
                        pass
                log("waitfornewblock failed; polling getbestblockhash this round")
        end = time.monotonic() + max_wait
        while not _stop and time.monotonic() < end:
            sleep_interruptible(a.poll_interval)
            try:
                h = _cli("getbestblockhash")
            except NodeError:
                return
            if isinstance(h, str) and self.tip and h != self.tip:
                return


# ---------------------------------------------------------------- main loop

def kick(a: argparse.Namespace) -> int:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.sendto(b"k", a.kick_socket)
    except OSError:
        return 1
    return 0


def run(a: argparse.Namespace) -> int:
    waiter = Waiter(a)
    last_hash: str | None = None
    last_height = 0
    next_refresh = 0.0
    backoff = 0.0
    log("blockclock-push started: detect=%s refresh=%ds auth=%s ntfy=%s" % (
        a.detect, a.refresh, a.auth, "on" if a.ntfy_url else "off"))
    first = True
    while not _stop:
        now = time.monotonic()
        if not first:
            if backoff:
                sleep_interruptible(backoff * (0.8 + 0.4 * random.random()))
            else:
                waiter.wait(next_refresh - now)
        first = False
        if _stop:
            break
        try:
            snap = snapshot()
        except NodeError as e:
            backoff = min(60.0, backoff * 2 if backoff else 2.0)
            log("node did not answer (%s); retry in ~%ds" % (e, backoff))
            continue
        waiter.tip = snap["hash"]
        new_block = snap["hash"] != last_hash
        due = time.monotonic() >= next_refresh
        if not new_block and not due:
            continue
        try:
            kind = push(a, snap)
        except PushError as e:
            backoff = max(e.retry_after, min(60.0, backoff * 2 if backoff else 2.0))
            log("push failed: %s; retry in ~%ds" % (e, backoff))
            if a.once:
                return 1
            continue
        backoff = 0.0
        next_refresh = time.monotonic() + a.refresh
        if new_block:
            is_forward = snap["height"] > last_height
            log("pushed block %d (%s)" % (snap["height"], kind))
            if last_hash is not None and is_forward and kind == "block":
                ntfy(a, snap)
            last_hash, last_height = snap["hash"], snap["height"]
        if a.once:
            return 0
    return 0


def main() -> int:
    a = parse()
    if a.kick:
        return kick(a)

    def stop(*_: Any) -> None:
        global _stop
        _stop = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    return run(a)


if __name__ == "__main__":
    raise SystemExit(main())
