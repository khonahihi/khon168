// ============================================================
// KHON168 • Local Status Page (http://khon168.invalid)
// Kiểm tra nhanh trạng thái Module, MITM, Gateway, Backend & Probe.
// ============================================================
(function () {
  var gw = "https://gateway.khonahihi.workers.dev";
  var reqUrl = String((typeof $request !== "undefined" && $request && $request.url) || "");
  function read(k) { try { return $persistentStore.read(k) || ""; } catch (e) { return ""; } }
  function write(k, v) { try { $persistentStore.write(String(v), k); } catch (e) {} }

  if (/\/probe\/on\b/i.test(reqUrl)) write("khon_probe_enabled", "1");
  else if (/\/probe\/off\b/i.test(reqUrl)) write("khon_probe_enabled", "0");
  else if (/\/probe\/clear\b/i.test(reqUrl)) write("khon_probe_last", "");

  var probeOn = read("khon_probe_enabled") === "1";
  var probeLast = read("khon_probe_last");
  var locketUser = read("khon_locket_user");
  var locketUid = read("khon_locket_uid");
  var accountLabel = locketUser
    ? "@" + locketUser + (locketUid ? " (UID: " + locketUid + ")" : "")
    : locketUid
      ? "UID: " + locketUid
      : "Chưa nhận diện";

  function finishHtml(ok, info) {
    var html = "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>" +
      "<title>KHON168 Status</title><style>body{font-family:-apple-system,sans-serif;background:#0b0f19;color:#e2e8f0;padding:24px;}" +
      ".card{background:#131a2a;border:1px solid #26324d;border-radius:14px;padding:18px;max-width:520px;margin:auto;}" +
      ".ok{color:#10b981;font-weight:700;}.err{color:#ef4444;font-weight:700;}" +
      ".btn{display:inline-block;padding:6px 12px;border-radius:8px;background:#f59e0b;color:#0b0f19;text-decoration:none;font-weight:700;margin-right:8px;font-size:13px;}" +
      "pre{background:#080b12;padding:10px;border-radius:8px;overflow:auto;font-size:12px;white-space:pre-wrap;word-break:break-all;}</style></head><body><div class='card'>" +
      "<h2>KHON168 Status</h2>" +
      "<p>Module &amp; MITM: <span class='ok'>Đang hoạt động</span></p>" +
      "<p>Gateway: <code>" + gw + "</code></p>" +
      "<p>Backend: <span class='" + (ok && info.ok ? "ok" : "err") + "'>" + (ok && info.ok ? "Online" : "Offline/Lỗi") + "</span></p>" +
      (ok && info.ok ? "<p>Templates: <b>" + (info.templateCount || 0) + "</b> • Filters: <b>" + (info.localFiltersCount || 0) + "</b> • AI: <b>" + ((info.aiProviders || []).join(", ") || "off") + "</b></p>" : "") +
      "<p>Tài khoản Locket: <b>" + accountLabel + "</b></p>" +
      "<hr style='border-color:#26324d'>" +
      "<p>API Probe: <span class='" + (probeOn ? "ok" : "err") + "'>" + (probeOn ? "ĐANG BẬT" : "Đang tắt") + "</span></p>" +
      "<p><a class='btn' href='http://khon168.invalid/probe/on'>Bật Probe</a><a class='btn' href='http://khon168.invalid/probe/off'>Tắt Probe</a><a class='btn' href='http://khon168.invalid/probe/clear'>Xóa Log</a></p>" +
      (probeLast ? "<pre>" + probeLast.replace(/</g, "&lt;") + "</pre>" : "<p style='color:#94a3b8;font-size:13px;'>Chưa có dữ liệu Probe.</p>") +
      "</div></body></html>";
    $done({
      response: {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
        body: html
      }
    });
  }

  if (typeof $httpClient === "undefined" || typeof $httpClient.get !== "function") {
    return finishHtml(false, {});
  }
  $httpClient.get({ url: gw + "/health", timeout: 10 }, function (err, res, body) {
    var ok = !err && res && Number(res.status || res.statusCode) === 200;
    var info = {};
    try { info = JSON.parse(body || "{}"); } catch (e) {}
    finishHtml(ok, info);
  });
})();
