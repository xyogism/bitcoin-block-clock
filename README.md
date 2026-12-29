# Bitcoin Block Clock

Minimalist, self-hosted Bitcoin block clock consisting of three parts:

1. **Pusher (`aegis/blockclock-push.py`)** — runs alongside a Bitcoin Core node (`bitcoin-cli`), detects new blocks via `waitfornewblock` (with polling and `blocknotify` fallbacks), and pushes whitelisted block snapshots to the relay.
2. **Relay (`timespace/blockclock-relay.py`)** — Python standard-library `asyncio` server that accepts snapshots on an authenticated ingest endpoint and serves public read-only JSON and Server-Sent Events (`/api/clock`, `/api/tip`, `/api/health`, `/api/stream`).
3. **Static site (`site/`)** — vanilla HTML/CSS/JS clock page with self-hosted Latin Modern fonts (`site/fonts/GUST-FONT-LICENSE.txt`) and an Apollonian gasket background. No CDNs or external fonts.

## Stack

- Python 3 (standard library only) for pusher, relay, and local dev server
- Static HTML, CSS, and vanilla JavaScript for the clock UI
- Optional `systemd` user/system unit templates and a sample Caddyfile in `aegis/` and `timespace/`

## Running locally

Preview the static site with mock/dev data locally:

```bash
python3 tests/devserver.py
```

Inspect relay and pusher options:

```bash
python3 timespace/blockclock-relay.py --help
python3 aegis/blockclock-push.py --help
```

See `docs/API.md` and `docs/DESIGN.md` for endpoint schemas and architecture details.

## Status

Working deployment package. Update the example hostnames, bind addresses, and token paths in the `.service` and Caddyfile templates before deploying.
