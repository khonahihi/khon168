// ============================================================
// KHON168 • Gateway Auth & Header Sanitizer
// Chạy sau 307 redirect tới Gateway để gỡ thông tin đăng nhập Locket
// trước khi request rời khỏi thiết bị.
// ============================================================
(function () {
  try {
    var url = String((typeof $request !== "undefined" && $request && $request.url) || "");
    if (!/^https:\/\/gateway\.khonahihi\.workers\.dev\/(?:generateFilteredImage|generateCaption)(?:\?.*)?$/i.test(url)) {
      return $done({});
    }
    var old = ($request && $request.headers) || {};
    var headers = {};
    Object.keys(old).forEach(function (name) {
      if (!/^(authorization|proxy-authorization|cookie|host)$/i.test(name)) {
        headers[name] = old[name];
      }
    });
    try {
      var tok = typeof $persistentStore !== "undefined" && $persistentStore.read("khon_access_token");
      if (tok && typeof tok === "string" && tok.trim()) {
        headers["X-Khon-Token"] = tok.trim();
      }
    } catch (e) {}
    headers["X-Khon-Client"] = "1";
    $done({ headers: headers });
  } catch (e) {
    $done({});
  }
})();
