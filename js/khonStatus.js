// ============================================================
// KHON168 • Local Status Page (http://khon168.invalid)
// Kiểm tra nhanh trạng thái Module, MITM, Gateway & Backend.
// ============================================================
(function () {
  var gw = "https://gateway.khonahihi.workers.dev";
  if (typeof $httpClient === "undefined" || typeof $httpClient.get !== "function") {
    return $done({
      response: {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
        body: "<h1>KHON168 Module Active</h1><p>MITM & Script đang hoạt động.</p>"
      }
    });
  }
  $httpClient.get({ url: gw + "/health", timeout: 10 }, function (err, res, body) {
    var ok = !err && res && Number(res.status || res.statusCode) === 200;
    var info = {};
    try { info = JSON.parse(body || "{}"); } catch (e) {}
    var html = "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>" +
      "<title>KHON168 Status</title><style>body{font-family:-apple-system,sans-serif;background:#0b0f19;color:#e2e8f0;padding:24px;}" +
      ".card{background:#131a2a;border:1px solid #26324d;border-radius:14px;padding:18px;max-width:480px;margin:auto;}" +
      ".ok{color:#10b981;font-weight:700;}.err{color:#ef4444;font-weight:700;}</style></head><body><div class='card'>" +
      "<h2>KHON168 Status</h2>" +
      "<p>Module &amp; MITM: <span class='ok'>Đang hoạt động</span></p>" +
      "<p>Gateway: <code>" + gw + "</code></p>" +
      "<p>Backend: <span class='" + (ok && info.ok ? "ok" : "err") + "'>" + (ok && info.ok ? "Online" : "Offline/Lỗi") + "</span></p>" +
      (ok && info.ok ? "<p>Templates: <b>" + (info.templateCount || 0) + "</b> • Filters: <b>" + (info.localFiltersCount || 0) + "</b> • AI: <b>" + ((info.aiProviders || []).join(", ") || "off") + "</b></p>" : "") +
      "</div></body></html>";
    $done({
      response: {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
        body: html
      }
    });
  });
})();
