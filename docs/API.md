# Public API (relay, read-only)

All responses: `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Access-Control-Allow-Origin: *`.
JSON field meanings for `/api/clock` are those of the original contract (orig/box-blockclock-20261120/API.md),
with these differences: `source_note` is the relay's own public sentence, `seconds_since_block` is computed
when served, `epoch` and `halving` are derived from `height`, `hash_short` is derived from `hash`, and a
`relay` object is added.

| endpoint | answer |
|---|---|
| `GET /api/clock` | 200 full snapshot + `relay: {last_push_at, stale}`. 503 `{ok:false, relay:{last_push_at:null, stale:true}}` before the first push. |
| `GET /api/tip` | 200 `{height, hash, time}`. 503 `{ok:false,...}` before the first push. |
| `GET /api/health` | 200 `{ok:true, height}`; 503 `{ok:false, height}` when nothing has been pushed for `--stale-after` seconds (default 1800); `height` is null if no block was ever seen. Nothing else is exposed. |
| `GET /api/stream` | Server-Sent Events. `retry: 5000`, then on connect the latest block (or, with `Last-Event-ID: N`, every held block above N). Per block: `event: block`, `id: <height>`, `data: {"height","hash","time","tx_count","reorg"}`. Comment heartbeat `: hb` every 25 s. Limits: 2 open streams per address (429), 200 in total (503), each stream closed after at most 1 hour with a final `retry: 5000`. |
| `OPTIONS` any of the above | 204 |

Reorg: if the tip hash changes at the same or a lower height (at most 10 blocks back), a `block` event with
`"reorg": true` is sent and no ntfy message. Anything deeper, or with a block time that goes backwards by more
than a reorg could explain, is rejected by the relay.

Private (not public): `POST /ingest` on the tailnet address, bearer token. Optional (decision 2, off by default):
`POST /api/ingest` on the public listener, HMAC-SHA256 over `"<timestamp>." + body`, headers `X-BC-Timestamp`, `X-BC-Signature`, +-60 s.

Limits (relay defaults): about 60 requests per minute per address across `/api/clock`, `/api/tip`, `/api/health` (429 + `Retry-After`);
GET, HEAD, OPTIONS only (405); a request body of any kind is 400.
