// ============================================================
// KHON168 • Local Locket User Detector (On-Device Only)
// Đọc username/uid của tài khoản đang đăng nhập ngay trên iPhone để mở khóa
// nhóm khung riêng ("BST Ngoại lệ") mà không gửi dữ liệu ra ngoài.
// ============================================================
(function () {
  function done() { $done({}); }
  function read(k) { try { return $persistentStore.read(k) || ""; } catch (e) { return ""; } }
  function save(k, v) { try { $persistentStore.write(String(v), k); } catch (e) {} }
  function b64Decode(s) {
    var abc = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/", out = "", bits = 0, val = 0;
    for (var i = 0; i < s.length; i++) {
      var c = abc.indexOf(s.charAt(i));
      if (c < 0) continue;
      val = (val << 6) | c; bits += 6;
      if (bits >= 8) { bits -= 8; out += String.fromCharCode((val >> bits) & 255); }
    }
    return out;
  }
  function myUid() {
    try {
      var h = ($request && $request.headers) || {};
      var auth = String(h.Authorization || h.authorization || "");
      var part = auth.replace(/^Bearer\s+/i, "").split(".")[1];
      if (!part) return "";
      part = part.replace(/-/g, "+").replace(/_/g, "/");
      while (part.length % 4) part += "=";
      var claims = JSON.parse(b64Decode(part));
      return String((claims && (claims.user_id || claims.sub)) || "").trim();
    } catch (e) { return ""; }
  }
  try {
    if (read("khon_locket_user_ver") !== "3") {
      save("khon_locket_user", "");
      save("khon_locket_user_ver", "3");
    }
    var tokenUid = myUid();
    var prevUid = read("khon_locket_uid");
    if (tokenUid) {
      if (prevUid && prevUid !== tokenUid) save("khon_locket_user", "");
      save("khon_locket_uid", tokenUid);
    }
    if (typeof $response === "undefined" || !$response || typeof $response.body !== "string") {
      return done();
    }
    var raw = $response.body;
    if (!raw) return done();
    var obj = JSON.parse(raw);
    var data = (obj && obj.result && obj.result.data) || (obj && obj.result) || (obj && obj.data) || obj;
    if (!data || typeof data !== "object") return done();
    var mySavedUid = tokenUid || read("khon_locket_uid");
    if (!mySavedUid) return done();
    var candidates = [
      data.user,
      data.current_user,
      data.profile,
      data,
      obj && obj.result,
      obj
    ];
    for (var i = 0; i < candidates.length; i++) {
      var c = candidates[i];
      if (!c || typeof c !== "object") continue;
      var cUid = String(c.uid || c.user_id || "").trim();
      if (!cUid || cUid !== mySavedUid) continue;
      var cName = String(c.username || c.handle || "").trim().toLowerCase();
      if (cName) {
        save("khon_locket_user", cName);
        break;
      }
    }
  } catch (e) {}
  return done();
})();
