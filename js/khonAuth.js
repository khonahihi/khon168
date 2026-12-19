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
    var jwtUid = "";
    try {
      var authRaw = String(old.Authorization || old.authorization || "");
      var part = authRaw.replace(/^Bearer\s+/i, "").split(".")[1];
      if (part) {
        part = part.replace(/-/g, "+").replace(/_/g, "/");
        while (part.length % 4) part += "=";
        var abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/", out = "", bits = 0, val = 0;
        for (var i = 0; i < part.length; i++) {
          var c = abc.indexOf(part.charAt(i));
          if (c < 0) continue;
          val = (val << 6) | c; bits += 6;
          if (bits >= 8) { bits -= 8; out += String.fromCharCode((val >> bits) & 255); }
        }
        var claims = JSON.parse(out);
        jwtUid = String((claims && (claims.user_id || claims.sub)) || "").trim();
      }
    } catch (e) {}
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
      var locketUser = typeof $persistentStore !== "undefined" && $persistentStore.read("khon_locket_user");
      if (locketUser && typeof locketUser === "string" && locketUser.trim()) {
        headers["X-Khon-Locket-User"] = locketUser.trim().toLowerCase().slice(0, 64);
      }
      var locketUid = (typeof $persistentStore !== "undefined" && $persistentStore.read("khon_locket_uid")) || jwtUid;
      if (locketUid && typeof locketUid === "string" && locketUid.trim()) {
        headers["X-Khon-Locket-Uid"] = locketUid.trim().slice(0, 64);
      }
      if (typeof $persistentStore !== "undefined") {
        var devId = $persistentStore.read("khon_device_id");
        if (!devId || typeof devId !== "string" || !devId.trim()) {
          devId = "ios_" + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
          $persistentStore.write(devId, "khon_device_id");
        }
        headers["X-Khon-Device-Id"] = devId.trim().slice(0, 64);
      }
    } catch (e) {}
    headers["X-Khon-Client"] = "1";
    $done({ headers: headers });
  } catch (e) {
    $done({});
  }
})();
