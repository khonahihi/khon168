/***********************************************
> KHON168 • Locket Photobooth, DigiCam & AI Filter Client (Shadowrocket)
> Tách biệt pha http-request / http-response qua $persistentStore theo fingerprint,
> hỗ trợ Photobooth nhiều tấm (captureId + shotIndex), DigiCam và AI Filter.
***********************************************/
var KHON_DEFAULT_GATEWAY_URL = "https://gateway.khonahihi.workers.dev";
var KHON_STORE_PREFIX = "khon_pb_v1_";
var KHON_STICKER_ID_MAP = {
  stk_rose_flower: "ai_rose_flower", rose_flower: "ai_rose_flower",
  stk_shrek_ogre: "ai_shrek_ogre", shrek_ogre: "ai_shrek_ogre",
  stk_superhero_cape: "ai_superhero_cape", superhero_cape: "ai_superhero_cape",
  stk_spooky_ghost: "ai_spooky_ghost", spooky_ghost: "ai_spooky_ghost",
  stk_pirate_hat: "ai_pirate_hat", pirate_hat: "ai_pirate_hat",
  stk_volcano_lava: "ai_volcano_lava", volcano_lava: "ai_volcano_lava",
  stk_rain_storm: "ai_rain_storm", rain_storm: "ai_rain_storm",
  stk_fortnite_llama: "ai_fortnite_llama", fortnite_llama: "ai_fortnite_llama",
  stk_watercolor_art: "ai_watercolor_art", watercolor_art: "ai_watercolor_art",
  stk_golden_hour: "ai_golden_hour", golden_hour: "ai_golden_hour",
  stk_jungle_leaf: "ai_jungle_leaf", jungle_leaf: "ai_jungle_leaf",
  stk_cute_zombie: "ai_cute_zombie", cute_zombie: "ai_cute_zombie",
  stk_fireworks: "ai_fireworks", fireworks: "ai_fireworks",
  stk_harry_potter: "ai_harry_potter", harry_potter: "ai_harry_potter",
  stk_minecraft: "ai_minecraft", minecraft: "ai_minecraft",
  stk_fire_flame: "ai_fire_flame", fire_flame: "ai_fire_flame",
  stk_giant_spider: "ai_giant_spider", giant_spider: "ai_giant_spider",
  stk_ocean_underwater: "ai_ocean_underwater", ocean_underwater: "ai_ocean_underwater",
  stk_ufo_alien: "ai_ufo_alien", ufo_alien: "ai_ufo_alien",
  stk_dio_disco: "disco_lights", disco: "disco_lights"
};

// SHA-256 đồng bộ (Shadowrocket JSC không đảm bảo luôn có WebCrypto)
function khonSha256(value) {
  var bytes = unescape(encodeURIComponent(value));
  var words = [], bitLength = bytes.length * 8;
  for (var i = 0; i < bytes.length; i++) {
    words[i >> 2] = (words[i >> 2] || 0) | (bytes.charCodeAt(i) << (24 - (i % 4) * 8));
  }
  words[bitLength >> 5] = (words[bitLength >> 5] || 0) | (0x80 << (24 - (bitLength % 32)));
  words[((bitLength + 64 >> 9) << 4) + 15] = bitLength;

  var h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  var k = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
  ];
  function r(x, n) { return (x >>> n) | (x << (32 - n)); }

  for (var offset = 0; offset < words.length; offset += 16) {
    var w = [], a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], hh = h[7];
    for (var j = 0; j < 64; j++) {
      if (j < 16) {
        w[j] = words[offset + j] | 0;
      } else {
        var x = w[j - 15], y = w[j - 2];
        w[j] = (((r(x, 7) ^ r(x, 18) ^ (x >>> 3)) + w[j - 16] + (r(y, 17) ^ r(y, 19) ^ (y >>> 10)) + w[j - 7]) | 0);
      }
      var t1 = (hh + (r(e, 6) ^ r(e, 11) ^ r(e, 25)) + ((e & f) ^ (~e & g)) + k[j] + w[j]) | 0;
      var t2 = ((r(a, 2) ^ r(a, 13) ^ r(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      hh = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    h = [(h[0] + a) | 0, (h[1] + b) | 0, (h[2] + c) | 0, (h[3] + d) | 0, (h[4] + e) | 0, (h[5] + f) | 0, (h[6] + g) | 0, (h[7] + hh) | 0];
  }
  return h.map(function (n) { return ("00000000" + (n >>> 0).toString(16)).slice(-8); }).join("");
}

(function () {
  var finished = false, watchdog = null;
  function finish(value) {
    if (finished) return;
    finished = true;
    if (watchdog) clearTimeout(watchdog);
    $done(value);
  }
  function read(key) { try { return $persistentStore.read(key) || ""; } catch (e) { return ""; } }
  function write(key, val) { try { return $persistentStore.write(String(val), key); } catch (e) { return false; } }
  function readJson(key) { try { return JSON.parse(read(key)); } catch (e) { return null; } }

  var configuredUrl = read("khon_gateway_url") || KHON_DEFAULT_GATEWAY_URL;
  var baseUrl = configuredUrl.replace(/\/+$/, "");
  if (!baseUrl || typeof $request === "undefined" || !$request) return finish({});

  var now = Date.now();
  var requestTtl = 90000;
  var captureTtl = 600000;
  var indexKey = KHON_STORE_PREFIX + "index";
  var latestRefKey = KHON_STORE_PREFIX + "latest";

  function remember(key, lifetime) {
    var entries = readJson(indexKey);
    if (!Array.isArray(entries)) entries = [];
    entries = entries.filter(function (entry) {
      if (!entry || typeof entry.key !== "string" || entry.key.indexOf(KHON_STORE_PREFIX) !== 0) return false;
      if (entry.key === key) return false;
      if (entry.until <= now) { write(entry.key, ""); return false; }
      return true;
    });
    entries.push({ key: key, until: now + lifetime });
    while (entries.length > 96) write(entries.shift().key, "");
    write(indexKey, JSON.stringify(entries));
  }

  function jsonResponse(body) {
    return {
      status: 200,
      headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
      body: body
    };
  }

  var rawBody = typeof $request.body === "string" ? $request.body : "";
  var responsePhase = typeof $response !== "undefined" && $response;

  if (responsePhase && !rawBody) {
    var latestKey = read(latestRefKey);
    var latestPending = latestKey ? readJson(latestKey) : null;
    if (latestPending && latestPending.body && !latestPending.consumed && now - latestPending.ts < requestTtl && now >= latestPending.ts) {
      latestPending.consumed = true;
      write(latestKey, JSON.stringify(latestPending));
      write(latestRefKey, "");
      return finish(jsonResponse(latestPending.body));
    }
    return finish({});
  }

  if (!rawBody) return finish({});
  var parsed;
  try { parsed = JSON.parse(rawBody); } catch (e) { return finish({}); }

  var data = parsed && parsed.data && typeof parsed.data === "object" ? parsed.data : parsed;
  var rawFilterId = String((data && (data.filter_id || data.filterId || data.presetId || data.uid || data.id || data.prompt)) || "").trim();
  var filterId = KHON_STICKER_ID_MAP[rawFilterId] || rawFilterId;
  var prompt = String((data && data.prompt) || "").trim();
  if (!filterId && !prompt) return finish({});

  var headers = $request.headers || {};
  var auth = "";
  Object.keys(headers).some(function (k) {
    if (k.toLowerCase() === "authorization") { auth = String(headers[k]); return true; }
    return false;
  });

  var accountFilter = khonSha256(JSON.stringify([auth, filterId]));
  var fingerprint = khonSha256(JSON.stringify([auth, filterId, rawBody]));
  var reqKey = KHON_STORE_PREFIX + "req_" + fingerprint;
  var captureKey = KHON_STORE_PREFIX + "cap_" + accountFilter;

  var pending = readJson(reqKey);
  if (!pending || pending.fingerprint !== fingerprint || pending.accountFilter !== accountFilter || now - pending.ts >= requestTtl || now < pending.ts) {
    pending = null;
  }
  if (!responsePhase && pending && pending.consumed) pending = null;

  function newId(label) {
    return khonSha256(JSON.stringify([label, accountFilter, Date.now(), Math.random()]));
  }

  if (!pending) {
    var capture = readJson(captureKey);
    if (!capture || now - capture.ts >= captureTtl || now < capture.ts || !capture.id || capture.complete) {
      var matchCount = /^pb_khung([234])_/i.exec(filterId);
      capture = {
        id: newId("capture"),
        next: 1,
        total: matchCount ? Number(matchCount[1]) : 1,
        complete: false,
        ts: now
      };
      write(captureKey, JSON.stringify(capture));
      remember(captureKey, captureTtl);
    }
    pending = {
      ts: now,
      fingerprint: fingerprint,
      accountFilter: accountFilter,
      requestId: "khon_" + Date.now() + "_" + newId("req"),
      captureId: capture.id,
      shotIndex: capture.next
    };
    if (write(reqKey, JSON.stringify(pending)) === false) return finish({});
    remember(reqKey, requestTtl);
  }

  if (responsePhase && pending.body) {
    pending.consumed = true;
    write(reqKey, JSON.stringify(pending));
    if (read(latestRefKey) === reqKey) write(latestRefKey, "");
    return finish(jsonResponse(pending.body));
  }

  if (typeof $httpClient === "undefined" || typeof $httpClient.post !== "function") return finish({});

  var outHeaders = {
    "Content-Type": "application/json; charset=utf-8",
    "X-Khon-Request-Id": pending.requestId,
    "X-Khon-Capture-Id": pending.captureId,
    "X-Khon-Shot-Index": String(pending.shotIndex)
  };
  var gatewayToken = read("khon_access_token");
  if (gatewayToken) outHeaders["X-Khon-Token"] = gatewayToken;
  if (auth) outHeaders.Authorization = auth;
  if (filterId) outHeaders["X-Khon-Filter-Id"] = filterId;
  if (prompt) outHeaders["X-Khon-Prompt"] = prompt.slice(0, 200);

  watchdog = setTimeout(function () { finish({}); }, 50000);

  try {
    $httpClient.post({ url: baseUrl + "/generateFilteredImage", headers: outHeaders, body: rawBody, timeout: 45 }, function (error, response, result) {
      if (finished) return;
      var status = response ? Number(response.status || response.statusCode || 0) : 0;
      if (error || status !== 200 || !result) return finish({});

      var bodyStr = typeof result === "string" ? result : JSON.stringify(result);
      var resultObj;
      try { resultObj = JSON.parse(bodyStr); } catch (e) { return finish({}); }
      if (!resultObj || typeof resultObj !== "object" || Array.isArray(resultObj)) return finish({});

      var current = readJson(reqKey);
      if (!current || current.requestId !== pending.requestId) return finish({});

      var meta = resultObj.result && typeof resultObj.result === "object" && !Array.isArray(resultObj.result) ? resultObj.result : resultObj;
      var capId = meta.khon_capture_id || meta.chunn_capture_id;
      var shotIdx = Number(meta.khon_shot_index !== undefined ? meta.khon_shot_index : meta.chunn_shot_index);
      var totalShots = meta.khon_total_shots !== undefined ? meta.khon_total_shots : meta.chunn_total_shots;
      var capComplete = typeof meta.khon_capture_complete === "boolean" ? meta.khon_capture_complete : meta.chunn_capture_complete;

      var state = readJson(captureKey);
      if (
        capId === pending.captureId &&
        shotIdx === pending.shotIndex &&
        typeof capComplete === "boolean" &&
        Number.isInteger(totalShots) && totalShots >= 1 && totalShots <= 4 &&
        state && state.id === pending.captureId && state.next === pending.shotIndex
      ) {
        state.total = totalShots;
        state.complete = capComplete;
        state.next = pending.shotIndex + 1;
        state.ts = Date.now();
        write(captureKey, JSON.stringify(state));
        remember(captureKey, captureTtl);
      }

      pending.body = bodyStr;
      pending.consumed = !responsePhase;
      write(reqKey, JSON.stringify(pending));
      remember(reqKey, requestTtl);
      if (!responsePhase) write(latestRefKey, reqKey);
      finish(responsePhase ? jsonResponse(bodyStr) : { response: jsonResponse(bodyStr) });
    });
  } catch (e) {
    finish({});
  }
})();
