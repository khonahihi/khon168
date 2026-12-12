// ============================================================
// KHON168 • API Response Probe (Read-Only, Opt-In)
// Chỉ chạy khi bật Probe tại http://khon168.invalid/probe/on.
// Chỉ lưu tên key và kiểu dữ liệu JSON (không lưu ảnh, URL hay token).
// ============================================================
(function () {
  function read(k) { try { return $persistentStore.read(k) || ""; } catch (e) { return ""; } }
  function write(k, v) { try { $persistentStore.write(String(v), k); } catch (e) {} }
  if (read("khon_probe_enabled") !== "1") return $done({});

  function typeOf(v) {
    if (v === null) return "null";
    return Object.prototype.toString.call(v) === "[object Array]" ? "array" : typeof v;
  }
  function shape(v, depth) {
    var t = typeOf(v);
    if (t === "object") {
      if (depth <= 0) return "{...}";
      var out = [], keys = Object.keys(v);
      for (var i = 0; i < keys.length && i < 25; i++) {
        out.push(String(keys[i]).slice(0, 40) + ":" + shape(v[keys[i]], depth - 1));
      }
      return "{" + out.join(",") + "}";
    }
    if (t === "array") {
      if (!v.length) return "[]";
      return "[" + shape(v[0], depth - 1) + "]";
    }
    return t;
  }

  try {
    var url = String(($request && $request.url) || "");
    var path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
    var res = typeof $response !== "undefined" && $response ? $response : {};
    var headers = res.headers || {};
    var ctype = "";
    Object.keys(headers).some(function (k) {
      if (k.toLowerCase() === "content-type") { ctype = String(headers[k]); return true; }
      return false;
    });
    var body = typeof res.body === "string" ? res.body : "";
    var parsedShape = "empty";
    if (body) {
      var jsonStr = body;
      if (/^data:\s*/m.test(body)) {
        var m = body.match(/data:\s*(\{[^\n]+\})/);
        if (m) jsonStr = m[1];
      }
      try {
        parsedShape = shape(JSON.parse(jsonStr), 3);
      } catch (e) {
        parsedShape = "non-json(" + body.length + ")";
      }
    }
    write("khon_probe_last", JSON.stringify({
      ts: new Date().toISOString(),
      path: path,
      status: res.status || res.statusCode || 0,
      contentType: ctype,
      shape: parsedShape,
    }));
  } catch (e) {}
  return $done({});
})();
