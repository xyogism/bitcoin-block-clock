/* Block clock — data layer. Contract: API.md (GET /api/clock) plus relay{last_push_at,stale}.
 * Updates: /api/stream (SSE) pings on each block; /api/clock is polled as the fallback.
 * One mapping function (mapClock) turns the JSON into what the page renders.
 * Nothing is invented: if the node has not answered, every value is a dash.
 */
(function () {
  "use strict";
  var API = "/api/clock", STREAM = "/api/stream";
  var POLL_MS = 10000, POLL_SSE_MS = 30000, BACKOFF_MS = 30000, STALE_S = 90;
  /* config.json (all optional): author, timezone ("local" = the visitor's own, "UTC", or an IANA name),
   * ntfy_url (public topic to advertise), portal_url (adds a small sign-in link). */
  var CFG = { author: null, timezone: "local", ntfy_url: null, portal_url: null };
  var TZ;  // undefined = the visitor's own time zone
  var sseUp = false, es = null, pollTimer = null, polling = false;
  var $ = function (id) { return document.getElementById(id); };

  var last = null;          // last good mapped snapshot
  var lastAt = 0;           // performance.now() when it arrived
  var lastHeight = null;
  var lastError = null;

  var nf = new Intl.NumberFormat("en-US");
  function int(n) { return n == null ? "\u2014" : nf.format(n).replace(/,/g, "\u2009"); }
  function dec(n, d) { return n == null ? "\u2014" : Number(n).toFixed(d); }
  function btc(sats) { return sats == null ? "\u2014" : (sats / 1e8).toFixed(3).replace(/\.?0+$/, "") + " BTC"; }
  function sats(n) { return n == null ? "\u2014" : int(n) + " sat"; }
  function when(unix) {
    if (unix == null) return "\u2014";
    return new Intl.DateTimeFormat("en-US", tzopts({ hour: "numeric", minute: "2-digit", timeZoneName: "short" })).format(new Date(unix * 1000));
  }
  function day(unix) {
    return new Intl.DateTimeFormat("en-US", tzopts({ day: "numeric", month: "long", year: "numeric" })).format(new Date(unix * 1000));
  }
  function tzopts(o) { if (TZ) o.timeZone = TZ; return o; }
  function dur(s) {
    s = Math.max(0, Math.floor(s));
    var h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
    var p = function (v) { return (v < 10 ? "0" : "") + v; };
    return (h ? h + ":" + p(m) : m) + ":" + p(x);
  }
  function set(id, v) { var e = $(id); if (e) e.textContent = v; }

  /* The one mapping function. Field names are exactly those in API.md. */
  function mapClock(j) {
    if (!j || j.ok !== true || typeof j.height !== "number") return null;
    var e = j.estimates_sat_vb || {}, p = j.feerate_percentiles_sat_vb || {}, m = j.mempool || {};
    return {
      note: j.source_note, synced: j.synced === true, progress: j.verification_progress,
      height: j.height, hash: j.hash, hashShort: j.hash_short, time: j.time,
      since: j.seconds_since_block, fetchedAt: j.fetched_at, txs: j.tx_count, subsidy: j.subsidy_sats,
      medFee: j.median_fee_sats, avgFee: j.avg_fee_sats, p10: p.p10, p90: p.p90,
      est: [e.next, e.half_hour, e.hour].map(function (x) { return x || {}; }),
      mpTx: m.tx, mpVb: m.vbytes, mpFee: m.total_fee_btc, mpMin: m.min_fee_sat_vb,
      difficulty: j.difficulty, epoch: j.epoch || {}, halving: j.halving || {},
      relayStale: !!(j.relay && j.relay.stale)
    };
  }

  function render(d) {
    set("height", int(d.height)); set("d-height", int(d.height));
    var h = $("hash"); h.textContent = d.hashShort || "\u2014"; h.title = d.hash || "";
    set("txs", int(d.txs)); set("subsidy", btc(d.subsidy)); set("tip-time", when(d.time));
    ["1", "3", "6"].forEach(function (k, i) {
      var x = d.est[i];
      set("e" + k, x.sat_per_vB == null ? "no estimate" : dec(x.sat_per_vB, 2));
      set("e" + k + "b", x.blocks == null ? int(x.target) : int(x.blocks));
    });
    set("pct", d.p10 == null ? "\u2014" : d.p10 + "\u2013" + d.p90);
    set("medfee", sats(d.medFee)); set("avgfee", sats(d.avgFee));
    set("mp-tx", int(d.mpTx));
    set("mp-vb", d.mpVb == null ? "\u2014" : dec(d.mpVb / 1048576, 2) + " vMB");
    set("mp-fee", d.mpFee == null ? "\u2014" : dec(d.mpFee, 4) + " BTC");
    set("mp-min", d.mpMin == null ? "\u2014" : dec(d.mpMin, 2) + " sat/vB");
    var ep = d.epoch, eta = d.fetchedAt + (ep.blocks_remaining || 0) * 600;
    set("ep-done", int(ep.blocks_done)); set("ep-left", int(ep.blocks_remaining)); set("ep-eta", day(eta));
    set("diff", d.difficulty == null ? "\u2014" : (d.difficulty / 1e12).toFixed(2) + " \u00d7 10\u00b9\u00b2");
    var pc = (ep.progress || 0) * 100;
    $("ep-fill").style.width = pc + "%"; $("ep-bar").setAttribute("aria-valuenow", ep.blocks_done || 0);
    set("ep-start", int(ep.start_height)); set("ep-next", int(ep.next_height)); set("ep-pct", pc.toFixed(1) + "%");
    var hv = d.halving, hs = hv.next_height - 210000, hp = (d.height - hs) / 210000 * 100;
    set("hv-h", int(hv.next_height)); set("hv-left", int(hv.blocks_remaining)); set("hv-era", hv.era == null ? "\u2014" : hv.era);
    set("hv-eta", day(d.fetchedAt + hv.blocks_remaining * 600));
    $("hv-fill").style.width = hp + "%";
    set("hv-start", int(hs)); set("hv-next", int(hv.next_height)); set("hv-pct", hp.toFixed(1) + "%");
    if (d.note) set("source-note", d.note.replace(/^This is real node data\.\s*/, ""));
    set("sync-pct", d.progress == null ? "\u2014" : (d.progress * 100).toFixed(2) + "%");
    if (lastHeight != null && d.height !== lastHeight) {
      document.body.classList.add("newblock");
      setTimeout(function () { document.body.classList.remove("newblock"); }, 2500);
    }
    lastHeight = d.height;
  }

  function tick() {
    var now = new Date();
    set("today", new Intl.DateTimeFormat("en-US", tzopts({ day: "numeric", month: "long", year: "numeric" })).format(now));
    if (!last) return;
    var age = (performance.now() - lastAt) / 1000;
    var since = (last.since != null ? last.since : last.fetchedAt - last.time) + age;
    var s = $("since"); s.textContent = dur(since); s.classList.toggle("late", since > 3600);
    var paused = last.relayStale, lost = age > STALE_S;
    var state = (paused || lost) ? "stale" : !last.synced ? "syncing" : "live";
    document.body.setAttribute("data-state", state);
    if (state === "stale") {
      set("stale-title", paused ? "Feed paused." : "Connection lost.");
      set("stale-msg", paused
        ? "The node has not reported for a while. The last block was found " + dur(since) + " ago; figures below are from the last report."
        : "No answer from the server for " + dur(age) + "; figures below are from the last answer.");
    }
    set("status-text", state === "stale" ? (paused ? "feed paused \u2014 waiting for the node" : "connection lost \u2014 last answer " + dur(age) + " ago") :
      state === "syncing" ? "live \u2014 node still syncing" :
      "live \u2014 real data from the operator\u2019s own node" + (sseUp ? " \u00b7 streaming" : " \u00b7 polling"));
  }

  function awaiting(why) {
    lastError = why;
    if (last) return;   // keep showing the last real answer; tick() marks it stale
    document.body.setAttribute("data-state", "awaiting");
    set("status-text", "awaiting node data\u2026");
    set("await-why", why);
  }

  /* One fetch of /api/clock. Resolves true on a good answer. */
  function fetchClock() {
    return fetch(API, { cache: "no-store", credentials: "omit", headers: { Accept: "application/json" } })
      .then(function (r) { return r.json().catch(function () { return null; }).then(function (j) { return { r: r, j: j }; }); })
      .then(function (x) {
        var d = mapClock(x.j);
        if (!d) { awaiting(x.j && x.j.error ? x.j.error : "The node did not answer (HTTP " + x.r.status + ")."); return false; }
        last = d; lastAt = performance.now(); lastError = null;
        render(d); tick();
        return true;
      })
      .catch(function () { awaiting("Could not reach /api/clock."); return false; });
  }

  function schedule(ms) { clearTimeout(pollTimer); pollTimer = setTimeout(poll, ms); }
  function poll() {
    if (document.hidden) { schedule(POLL_MS); return; }
    if (polling) return;
    polling = true;
    fetchClock().then(function (ok) { polling = false; schedule(ok ? (sseUp ? POLL_SSE_MS : POLL_MS) : BACKOFF_MS); });
  }

  /* The ping: one "block" event per new block. We only use it as a trigger and then read /api/clock,
   * so there is a single source of truth for what is rendered. EventSource reconnects by itself
   * (the server asks for 5 s) and sends Last-Event-ID, so no block is missed across a reconnect. */
  function listen() {
    if (!window.EventSource) return;
    es = new EventSource(STREAM);
    es.addEventListener("open", function () { sseUp = true; tick(); });
    es.addEventListener("error", function () {
      sseUp = false; tick();
      /* A dropped connection is retried by the browser itself. But if the server answered with an error
       * (stream limit reached: 429/503) the browser gives up for good; try again later, and meanwhile poll. */
      if (es && es.readyState === 2) { es.close(); setTimeout(listen, 45000 + Math.random() * 30000); }
    });
    es.addEventListener("block", function () { fetchClock().then(function (ok) { if (ok) schedule(POLL_SSE_MS); }); });
  }

  function applyConfig(c) {
    for (var k in c) if (Object.prototype.hasOwnProperty.call(CFG, k)) CFG[k] = c[k];
    TZ = (CFG.timezone && CFG.timezone !== "local") ? CFG.timezone : undefined;
    try { if (TZ) new Intl.DateTimeFormat("en-US", { timeZone: TZ }); } catch (e) { TZ = undefined; }
    if (CFG.author) set("author", CFG.author);
    var o = location.origin;
    set("sub-stream", o + "/api/stream"); set("sub-tip", o + "/api/tip"); set("sub-clock", o + "/api/clock");
    if (CFG.ntfy_url) { set("sub-ntfy", CFG.ntfy_url); $("sub-ntfy-li").hidden = false; }
    if (CFG.portal_url && /^https:\/\//.test(CFG.portal_url)) { $("portal-link").href = CFG.portal_url; $("portal-wrap").hidden = false; }
    tick();
  }

  if (window.Gasket) {
    var w = Math.min(window.innerWidth, 1152);
    Gasket.render($("gasket"), { pxPerUnit: w / 8, minRadiusPx: 0.8 });
  }
  setInterval(tick, 1000); tick();
  fetch("config.json", { cache: "no-store", credentials: "omit" })
    .then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; })
    .then(function (c) { applyConfig(c && typeof c === "object" ? c : {}); poll(); listen(); });
  window.__mapClock = mapClock;  // for tests only
})();
