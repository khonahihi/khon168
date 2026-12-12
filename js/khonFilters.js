/***********************************************
> KHON168 • Locket Photobooth, DigiCam & AI Filter Client
> Cơ chế 307 Redirect: điều hướng request /generateFilteredImage sang Cloudflare Gateway
> để Locket iOS tự re-POST và nhận phản hồi thật (JSON hoặc SSE text/event-stream).
***********************************************/
var KHON_DEFAULT_GATEWAY_URL = "https://gateway.khonahihi.workers.dev";
var KHON_BOOTH_ID_KEY = "khon_booth_id_v1";

(function () {
  if (typeof $request === "undefined" || !$request) return $done({});
  if (($request.method || "POST").toUpperCase() !== "POST") return $done({});

  function read(key) { try { return $persistentStore.read(key) || ""; } catch (e) { return ""; } }
  function write(key, val) { try { return $persistentStore.write(String(val), key); } catch (e) { return false; } }

  var configuredUrl = read("khon_gateway_url") || KHON_DEFAULT_GATEWAY_URL;
  var baseUrl = configuredUrl.replace(/\/+$/, "");
  if (!baseUrl) return $done({});

  var boothId = read(KHON_BOOTH_ID_KEY);
  if (!/^[a-f0-9]{32}$/.test(boothId)) {
    boothId = "";
    for (var i = 0; i < 32; i++) {
      boothId += "0123456789abcdef".charAt(Math.floor(Math.random() * 16));
    }
    write(KHON_BOOTH_ID_KEY, boothId);
  }

  var target = baseUrl + "/generateFilteredImage?d=" + boothId;
  var token = read("khon_access_token");
  if (token) target += "&k=" + encodeURIComponent(token);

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
