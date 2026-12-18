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
    var userObj = (data.user && typeof data.user === "object") ? data.user : data;
    var uid = String(userObj.uid || userObj.user_id || data.uid || data.user_id || "").trim();
    var mySavedUid = tokenUid || read("khon_locket_uid");
    if (!mySavedUid || !uid || uid !== mySavedUid) return done();
    var username = String(userObj.username || userObj.handle || data.username || data.handle || "").trim().toLowerCase();
    if (username) save("khon_locket_user", username);
  } catch (e) {}
  return done();
})();
