/* API page: replaces the default base URL in the examples with this site's own origin,
 * and shows the ntfy topic when config.json names one. Without JavaScript the page reads the same,
 * with the default address. */
(function () {
  "use strict";
  var DEFAULT = "https://btc.xyogism.lol", o = location.origin;
  if (o && o !== DEFAULT && /^https?:/.test(o)) {
    var els = document.querySelectorAll("#base, pre.code");
    for (var i = 0; i < els.length; i++) els[i].textContent = els[i].textContent.split(DEFAULT).join(o);
  }
  fetch("config.json", { cache: "no-store", credentials: "omit" })
    .then(function (r) { return r.ok ? r.json() : {}; }).catch(function () { return {}; })
    .then(function (c) {
      if (c && typeof c.ntfy_url === "string" && /^https:\/\//.test(c.ntfy_url)) {
        document.getElementById("ntfy-url").textContent = c.ntfy_url;
        document.getElementById("ntfy-li").hidden = false;
      }
    });
})();
