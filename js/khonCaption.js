// ============================================================
// KHON168 • Local Caption Bridge (307 Redirect -> Cloudflare Gateway)
// Cơ chế 307 Redirect giống khonFilters.js để Locket iOS tự re-POST
// sang Cloudflare Worker Edge (/generateCaption) không qua JavaScriptCore body limit.
// ============================================================
var KHON_DEFAULT_GATEWAY_URL = "https://gateway.khonahihi.workers.dev";

(function () {
  if (typeof $request === "undefined" || !$request) return $done({});
  if (($request.method || "POST").toUpperCase() !== "POST") return $done({});

  function read(key) { try { return $persistentStore.read(key) || ""; } catch (e) { return ""; } }

  var configuredUrl = read("khon_gateway_url") || KHON_DEFAULT_GATEWAY_URL;
  var baseUrl = configuredUrl.replace(/\/+$/, "");
  if (!baseUrl) return $done({});

  var target = baseUrl + "/generateCaption";
  var token = read("khon_access_token");
  if (token) target += "?k=" + encodeURIComponent(token);

  $done({
    response: {
      status: 307,
      headers: {
        "Location": target,
        "Cache-Control": "no-store",
        "Content-Length": "0"
      },
      body: ""
    }
  });
})();
