# Block clock page — design notes (devOPA, 20 Nov 2026)

Static HTML/CSS/vanilla JS. No CDN, no external fonts, no trackers; a CSP meta
tag restricts everything to 'self'.

Files
- index.html      — dark LaTeX article: \maketitle header, abstract, numbered
                    sections, amsthm-style Definition/Theorem/Lemma/Corollary,
                    booktabs fee table, the Apollonian figure, "Model. coming soon..."
- css/clock.css   — styling; @font-face points at the Latin Modern woff2 files
                    already in fonts/ (lmroman10 regular/italic/bold/bolditalic,
                    lmromancaps10, lmmono10). GUST license is in fonts/.
- js/clock.js     — subscribes to /api/stream (SSE) and re-reads GET /api/clock on each block event; polls it every 10 s
                    when the stream is down, every 30 s while it is up (30 s after a failure; pauses while the tab is hidden). One mapping function, mapClock(),
                    reads the field names in API.md (sha f7619d0a…) exactly.
                    Time since block = seconds_since_block + local elapsed since
                    the response arrived, so it never jumps backwards or depends on
                    the viewer's clock. Countdowns use blocks_remaining × 600 s.
                    Times are shown in the visitor's own zone (config.json can set "UTC" or an IANA name).
- js/gasket.js    — generates the strip packing live in SVG: four r=1 circles
                    between y=0 and y=2, gaps filled by the complex Descartes
                    reflection (lines = curvature 0, kz = outward normal). Strokes
                    only, no fills, no labels. Curvatures 1, 4, 9, 12, 16, …
                    match the reference image. site/gasket.svg is not used.

States (body[data-state])
- awaiting — no good answer yet (or 503 / network error): every value is a dash
             and a banner says nothing on the page is a measurement.
- live     — ok:true, synced:true, last answer < 60 s old.
- syncing  — ok:true but synced:false (banner shows verification progress).
- stale    — the last good answer is > 60 s old; values stay, banner says how old.
There is no demo mode: the page never shows numbers that did not come from the node.
