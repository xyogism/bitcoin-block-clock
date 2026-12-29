# Site block for the system Caddyfile on timespace. Add ONLY at cutover, after a backup (see README).
# Matches BTC-CLOCK-PLAN section 7, with two small changes: `/api` and `/api/` redirect to the static docs page /api.html, and `encode` is not applied to /api/stream, because
# compression can buffer a live event stream. No `log` directive on purpose: no visitor IPs are stored.
btc.example.com {
	# If the system Caddyfile has a GLOBAL `log` directive, this site inherits it and visitor IPs would be recorded.
	# Check at cutover (grep -n 'log' /etc/caddy/Caddyfile); if one exists, uncomment the next three lines:
	#log {
	#	output discard
	#}
	header {
		Strict-Transport-Security "max-age=31536000"
		Content-Security-Policy "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
		Referrer-Policy "no-referrer"
		X-Content-Type-Options "nosniff"
	}
	# the docs page lives at /api.html (static); send /api and /api/ there instead of to the relay
	@apiroot path /api /api/
	redir @apiroot /api.html 302
	handle /api/stream {
		reverse_proxy 127.0.0.1:8788 {
			flush_interval -1
		}
	}
	handle /api/* {
		encode zstd gzip
		reverse_proxy 127.0.0.1:8788
	}
	handle {
		encode zstd gzip
		root * /opt/blockclock/site
		file_server
	}
}

# Decision 1 (where www.xyogism.lol goes) is a separate, existing site block; one of:
#   www.xyogism.lol { redir https://btc.example.com{uri} permanent }          # to the clock
#   (or leave it pointing at the portal's new name: portal.portal.example.com)
# Rate and connection limits are enforced by the relay itself (stock Caddy has no rate_limit module); nothing to add here.
# Port 8787 (ingest) is deliberately NOT in Caddy.
