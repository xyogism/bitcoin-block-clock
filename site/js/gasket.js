/* Apollonian strip packing — monochrome, unlabelled.
 * Four equal circles (r = 1) sit in a row between the lines y = 0 and y = 2.
 * Each curvilinear gap (two circles + one line) is filled recursively with
 * the complex Descartes reflection  k' = 2(ka+kb+kc) - kd,
 *                                   k'z' = 2(ka za + kb zb + kc zc) - kd zd,
 * where a line has k = 0 and "k z" = its outward unit normal.
 * No colour fills, no numbers. Vanilla JS, no dependencies.
 */
(function (root) {
  "use strict";
  // circle: {k, x, y}   x,y here are k*z (curvature-weighted centre)
  function C(k, cx, cy) { return { k: k, x: k * cx, y: k * cy }; }
  function L(nx, ny) { return { k: 0, x: nx, y: ny }; }
  function refl(a, b, c, d) {
    return { k: 2 * (a.k + b.k + c.k) - d.k,
             x: 2 * (a.x + b.x + c.x) - d.x,
             y: 2 * (a.y + b.y + c.y) - d.y };
  }
  function generate(minR, maxCount) {
    var out = [];
    var big = [C(1, 1, 1), C(1, 3, 1), C(1, 5, 1), C(1, 7, 1)];
    big.forEach(function (c) { out.push({ x: c.x, y: c.y, r: 1, depth: 0 }); });
    var top = L(0, 1), bot = L(0, -1);   // y = 2 and y = 0, outward normals
    var stack = [];
    for (var i = 0; i < 3; i++) {
      var a = big[i], b = big[i + 1], mx = 2 * i + 2;
      [[top, 1.75], [bot, 0.25]].forEach(function (p) {
        var s = C(4, mx, p[1]);
        out.push({ x: mx, y: p[1], r: 0.25, depth: 1 });
        stack.push([a, b, s, p[0], 2]);   // replace line  -> k = 12
        stack.push([a, p[0], s, b, 2]);   // replace b
        stack.push([b, p[0], s, a, 2]);   // replace a
      });
    }
    while (stack.length && out.length < maxCount) {
      var q = stack.pop();
      var n = refl(q[0], q[1], q[2], q[3]);
      if (n.k <= 0) continue;
      var r = 1 / n.k;
      if (r < minR) continue;
      out.push({ x: n.x / n.k, y: n.y / n.k, r: r, depth: q[4] });
      stack.push([q[0], q[1], n, q[2], q[4] + 1]);
      stack.push([q[0], q[2], n, q[1], q[4] + 1]);
      stack.push([q[1], q[2], n, q[0], q[4] + 1]);
    }
    return out;
  }
  function circlePath(c, s, ox, oy) {
    var x = (ox + c.x * s), y = (oy + c.y * s), r = c.r * s;
    var f = function (v) { return Math.round(v * 100) / 100; };
    return "M" + f(x - r) + " " + f(y) + "a" + f(r) + " " + f(r) + " 0 1 0 " + f(2 * r) +
           " 0a" + f(r) + " " + f(r) + " 0 1 0 " + f(-2 * r) + " 0";
  }
  /* Render into an <svg>. Units: 1 circle radius = S user units. */
  function render(svg, opts) {
    opts = opts || {};
    var S = 100, pad = 6, W = 8 * S + 2 * pad, H = 2 * S + 2 * pad;
    var minR = (opts.minRadiusPx || 0.9) / (opts.pxPerUnit || 150);
    var circles = generate(minR, opts.maxCount || 6000);
    var NS = "http://www.w3.org/2000/svg";
    svg.setAttribute("viewBox", "0 0 " + W + " " + H);
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "Apollonian strip packing: four equal tangent circles between two parallel lines, the gaps filled recursively.");
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var tiers = [[], [], [], []];
    circles.forEach(function (c) {
      var t = c.r >= 1 ? 0 : c.r >= 0.1 ? 1 : c.r >= 0.02 ? 2 : 3;
      tiers[t].push(circlePath(c, S, pad, pad));
    });
    var g = document.createElementNS(NS, "g");
    g.setAttribute("class", "gasket");
    g.setAttribute("fill", "none");
    g.setAttribute("stroke", "currentColor");
    var lines = document.createElementNS(NS, "path");
    lines.setAttribute("d", "M" + pad + " " + pad + "H" + (W - pad) + "M" + pad + " " + (H - pad) + "H" + (W - pad));
    lines.setAttribute("class", "g-line");
    g.appendChild(lines);
    var widths = [1.4, 0.9, 0.55, 0.35], ops = [0.95, 0.8, 0.6, 0.42];
    tiers.forEach(function (d, i) {
      if (!d.length) return;
      var p = document.createElementNS(NS, "path");
      p.setAttribute("d", d.join(""));
      p.setAttribute("stroke-width", widths[i]);
      p.setAttribute("stroke-opacity", ops[i]);
      p.setAttribute("class", "g-tier g-tier-" + i);
      g.appendChild(p);
    });
    svg.appendChild(g);
    return circles.length;
  }
  root.Gasket = { generate: generate, render: render };
})(typeof window !== "undefined" ? window : globalThis);
