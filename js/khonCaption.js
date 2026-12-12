// ============================================================
// KHON168 • Local Caption Bridge (Breaking News & Quote)
// Endpoint: /generateCaption (không cần gọi AI / Backend)
// Author: Khon
// ============================================================
(function () {
  if (typeof $request === "undefined" || !$request) return $done({});
  if (($request.method || "POST").toUpperCase() !== "POST") return $done({});
  var raw = typeof $request.body === "string" ? $request.body : "";
  var parsed = {};
  try { parsed = raw ? JSON.parse(raw) : {}; } catch (e) { parsed = {}; }
  var d = parsed && parsed.data && typeof parsed.data === "object" ? parsed.data : (parsed && typeof parsed === "object" ? parsed : {});

  var reqHeaders = ($request && $request.headers) || {};
  var accept = "";
  Object.keys(reqHeaders).some(function (k) {
    if (k.toLowerCase() === "accept") { accept = String(reqHeaders[k] || ""); return true; }
    return false;
  });
  var wantsStream = /text\/event-stream/i.test(accept);

  var textBlob = raw || JSON.stringify(d);
  var isNews = /breaking[_ -]*news|live[_ -]*now|tin nóng|headline/i.test(textBlob);

  function defaultValue(key, schema) {
    if (schema && Array.isArray(schema.enum) && schema.enum.length) return schema.enum[0];
    if (key === "category") return isNews ? "BREAKING NEWS" : "QUOTE";
    if (/^(author|author_name|attribution|source)$/i.test(key)) return "KHON168";
    return isNews ? "TIN NÓNG: Nhập nội dung của bạn..." : "Nhập trích dẫn của bạn...";
  }

  function buildFromSchema(s, key) {
    if (!s || typeof s !== "object") return defaultValue(key, null);
    if (s.type === "array") {
      var minItems = Number(s.minItems && s.minItems.value !== undefined ? s.minItems.value : s.minItems) || 1;
      var arr = [];
      for (var i = 0; i < Math.max(1, Math.min(minItems, 3)); i++) {
        arr.push(buildFromSchema(s.items || { type: "string" }, key));
      }
      return arr;
    }
    if (s.type === "object" || (s.properties && typeof s.properties === "object")) {
      var out = {};
      var props = s.properties || {};
      Object.keys(props).forEach(function (k) {
        out[k] = buildFromSchema(props[k], k);
      });
      return out;
    }
    return defaultValue(key, s);
  }

  var fmt = d.response_format || d.responseFormat;
  var nested = fmt && typeof fmt === "object" ? (fmt.json_schema || fmt) : null;
  var captionValue;
  if (nested && nested.schema && typeof nested.schema === "object") {
    captionValue = JSON.stringify(buildFromSchema(nested.schema, "caption"));
  } else {
    captionValue = isNews ? "TIN NÓNG: Nhập nội dung của bạn..." : "Nhập trích dẫn của bạn...";
  }

  var resultJson = JSON.stringify({ result: { caption: captionValue } });
  $done({
    response: {
      status: 200,
      headers: {
        "Content-Type": wantsStream ? "text/event-stream; charset=utf-8" : "application/json; charset=utf-8",
        "Cache-Control": "no-store"
      },
      body: wantsStream ? ("data: " + resultJson + "\n\n") : resultJson,
    },
  });
})();
