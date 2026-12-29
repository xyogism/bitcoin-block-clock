#!/usr/bin/env python3
"""Stand-in for Caddy during local tests: static site + /api/* proxy to the relay,
with the same security headers as the Caddy block. usage: devserver.py PORT RELAY_PORT"""
import http.client, http.server, mimetypes, os, socketserver, sys
ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "site")
PORT, RELAY = int(sys.argv[1]), int(sys.argv[2])
HDR = {"Strict-Transport-Security": "max-age=31536000",
       "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
       "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path.split("?")[0] in ("/api", "/api/"):
            self.send_response(302); self.send_header("Location", "/api.html"); self.send_header("Content-Length", "0"); self.end_headers(); return
        if self.path.startswith("/api/"): return self.proxy()
        p = self.path.split("?")[0]; p = "/index.html" if p == "/" else p
        f = os.path.realpath(os.path.join(ROOT, p.lstrip("/")))
        if not f.startswith(ROOT) or not os.path.isfile(f):
            self.send_response(404); [self.send_header(k, v) for k, v in HDR.items()]; self.send_header("Content-Length", "0"); self.end_headers(); return
        b = open(f, "rb").read()
        self.send_response(200); self.send_header("Content-Type", mimetypes.guess_type(f)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(b)))
        for k, v in HDR.items(): self.send_header(k, v)
        self.end_headers(); self.wfile.write(b)
    do_HEAD = do_GET
    def proxy(self):
        c = http.client.HTTPConnection("127.0.0.1", RELAY, timeout=None)
        fwd = {"X-Forwarded-For": self.client_address[0]}
        for k in ("Last-Event-ID", "Accept"):
            if self.headers.get(k): fwd[k] = self.headers[k]
        c.request(self.command, self.path, headers=fwd); r = c.getresponse()
        self.send_response(r.status)
        for k, v in r.getheaders():
            if k.lower() not in ("connection", "transfer-encoding", "content-length", "date", "server"): self.send_header(k, v)
        for k, v in HDR.items(): self.send_header(k, v)
        self.send_header("Connection", "close"); self.end_headers(); self.close_connection = True
        try:
            while True:
                d = r.read1(4096) if hasattr(r, "read1") else r.read(4096)
                if not d: break
                self.wfile.write(d); self.wfile.flush()
        except Exception: pass
class S(socketserver.ThreadingMixIn, http.server.HTTPServer): daemon_threads = True; allow_reuse_address = True
S(("127.0.0.1", PORT), H).serve_forever()
