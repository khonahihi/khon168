/**
 * KHON168 API Gateway — Cloudflare Worker
 *
 * Vai trò:
 * 1. Xác thực yêu cầu từ client/Shadowrocket (APP_ACCESS_TOKEN).
 * 2. Giảm tải VPS bằng Edge Cache (caches.default) cho /v1/camera/config, /v1/camera/catalog, /v1/presets.
 * 3. Phục vụ ảnh tạm /images/{name} và /pb-result/{name} trực tiếp từ R2 (nếu gắn IMAGES_BUCKET) kèm Edge Cache.
 * 4. Điều phối xử lý ảnh tới VPS, ký xác thực Worker-to-VPS bằng X-Worker-Secret + HMAC-SHA256.
 * 5. Chuyển tiếp đầy đủ header chuẩn X-Khon-* (và tương thích X-Chunn-*), viết lại outputUrl về Gateway.
 */

const MAX_BODY_BYTES = 64 * 1024;
const SAFE_IMAGE_NAME = /^[a-f0-9]{48}\.(?:png|jpg|webp)$/;
const CACHEABLE_GET_ROUTES = new Set(["/v1/camera/config", "/v1/camera/catalog", "/v1/presets"]);
const ANTI_REVOKE_DOMAINS = new Set([
  "api.revenuecat.com",
  "api.rc-backup.com",
  "firebaseremoteconfig.googleapis.com",
  "firebaseremoteconfigrealtime.googleapis.com",
]);
const GITHUB_RAW_BASE = "https://raw.githubusercontent.com/khonahihi/khon168/main";

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const bufA = enc.encode(a);
  const bufB = enc.encode(b);
  if (bufA.length !== bufB.length) return false;
  let diff = 0;
  for (let i = 0; i < bufA.length; i++) diff |= bufA[i] ^ bufB[i];
  return diff === 0;
}

async function sha256Hex(buffer) {
  const hash = await crypto.subtle.digest("SHA-256", buffer);
  return [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function signHmacSha256(secret, message) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sig = await crypto.subtle.sign("HMAC", key, enc.encode(message));
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function jsonError(status, code, message) {
  return new Response(JSON.stringify({ error: { code, message } }), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "Access-Control-Allow-Origin": "*",
    },
  });
}

function verifyClientAuth(request, env) {
  const expectedToken = (env.APP_ACCESS_TOKEN || "").trim();
  if (!expectedToken) return true;

  const authHeader = request.headers.get("Authorization") || "";
  const customHeader = request.headers.get("X-Khon-Token") || "";
  const queryToken = new URL(request.url).searchParams.get("k") || "";
  if (authHeader.startsWith("Bearer ") && timingSafeEqual(authHeader.slice(7).trim(), expectedToken)) {
    return true;
  }
  if (customHeader && timingSafeEqual(customHeader.trim(), expectedToken)) {
    return true;
  }
  if (queryToken && timingSafeEqual(queryToken.trim(), expectedToken)) {
    return true;
  }
  return false;
}

function edgeCache() {
  return typeof caches !== "undefined" && caches.default ? caches.default : null;
}

async function forwardToVps(request, env, pathWithQuery, bodyBuffer, ctx) {
  const vpsOrigin = (env.VPS_ORIGIN || "").trim().replace(/\/+$/, "");
  if (!vpsOrigin) {
    return jsonError(503, "gateway_not_configured", "Chưa cấu hình VPS_ORIGIN trên Worker.");
  }

  const pathOnly = pathWithQuery.split("?")[0];
  const canEdgeCache = request.method === "GET" && CACHEABLE_GET_ROUTES.has(pathOnly);
  const cache = canEdgeCache ? edgeCache() : null;
  const cacheKey = cache ? new Request(request.url, { method: "GET" }) : null;
  if (cache && cacheKey) {
    const cached = await cache.match(cacheKey);
    if (cached) return cached;
  }

  const targetUrl = `${vpsOrigin}${pathWithQuery}`;
  const headers = new Headers();
  const contentType = request.headers.get("Content-Type");
  if (contentType) headers.set("Content-Type", contentType);

  const forwardHeaders = [
    "Accept",
    "Authorization",
    "CF-Connecting-IP",
    "X-Forwarded-For",
    "X-Khon-Request-Id",
    "X-Khon-Capture-Id",
    "X-Khon-Shot-Index",
    "X-Khon-Filter-Id",
    "X-Khon-Prompt",
    "X-Chunn-Request-Id",
    "X-Chunn-Capture-Id",
    "X-Chunn-Shot-Index",
    "X-Chunn-Filter-Id",
    "X-Chunn-Prompt",
  ];
  for (const name of forwardHeaders) {
    const val = request.headers.get(name);
    if (val) headers.set(name, val);
  }
  headers.set("X-Forwarded-Proto", "https");
  headers.set("X-Forwarded-Host", new URL(request.url).host);

  if (env.WORKER_SHARED_SECRET) {
    headers.set("X-Worker-Secret", env.WORKER_SHARED_SECRET);
  }
  if (env.VPS_HMAC_SECRET) {
    const timestamp = Math.floor(Date.now() / 1000).toString();
    const bodyHash = await sha256Hex(bodyBuffer || new ArrayBuffer(0));
    const payload = `${timestamp}.${request.method.toUpperCase()}.${pathOnly}.${bodyHash}`;
    const signature = await signHmacSha256(env.VPS_HMAC_SECRET, payload);
    headers.set("X-Khon-Timestamp", timestamp);
    headers.set("X-Khon-Signature", signature);
  }

  const timeoutMs = Math.max(1000, Number(env.VPS_TIMEOUT_MS || "45000") || 45000);
  const init = {
    method: request.method,
    headers,
    body: request.method === "GET" || request.method === "HEAD" ? undefined : bodyBuffer,
    signal: AbortSignal.timeout(timeoutMs),
  };

  let vpsResponse;
  try {
    vpsResponse = await fetch(targetUrl, init);
  } catch (err) {
    if (err && (err.name === "TimeoutError" || err.name === "AbortError")) {
      return jsonError(504, "vps_timeout", "Máy chủ xử lý ảnh VPS phản hồi quá thời gian.");
    }
    return jsonError(502, "vps_unreachable", "Không thể kết nối tới máy chủ xử lý ảnh VPS.");
  }

  const respType = vpsResponse.headers.get("Content-Type") || "";
  if (respType.includes("text/event-stream")) {
    const rawText = await vpsResponse.text();
    const gatewayOrigin = new URL(request.url).origin;
    const rewritten = rawText.replace(
      /https?:\/\/[^"'\s]+\/images\/([a-f0-9]{48}\.(?:png|jpg|webp))/gi,
      `${gatewayOrigin}/images/$1`
    );
    return new Response(rewritten, {
      status: vpsResponse.status,
      headers: {
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Access-Control-Allow-Origin": "*",
      },
    });
  }
  if (respType.includes("application/json")) {
    let data;
    try {
      data = await vpsResponse.json();
    } catch {
      return jsonError(502, "invalid_vps_response", "Phản hồi JSON từ VPS không hợp lệ.");
    }

    const gatewayOrigin = new URL(request.url).origin;
    if (data && typeof data.filename === "string") {
      const publicImageUrl = `${gatewayOrigin}/images/${data.filename}`;
      data.outputUrl = publicImageUrl;
      if (data.result && typeof data.result === "object") {
        data.result.imageUrl = publicImageUrl;
        data.result.outputUrl = publicImageUrl;
        data.result.url = publicImageUrl;
        data.result.data = { ...(data.result.data && typeof data.result.data === "object" ? data.result.data : {}), output_url: publicImageUrl };
      }
    }

    const resp = new Response(JSON.stringify(data), {
      status: vpsResponse.status,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": canEdgeCache && vpsResponse.status === 200 ? "public, max-age=300" : "no-store",
        "X-Content-Type-Options": "nosniff",
        "Access-Control-Allow-Origin": "*",
      },
    });
    if (cache && cacheKey && vpsResponse.status === 200) {
      const putTask = cache.put(cacheKey, resp.clone());
      if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(putTask);
    }
    return resp;
  }

  const respHeaders = new Headers(vpsResponse.headers);
  respHeaders.set("Cache-Control", "no-store");
  respHeaders.set("X-Content-Type-Options", "nosniff");
  respHeaders.set("Access-Control-Allow-Origin", "*");
  return new Response(vpsResponse.body, {
    status: vpsResponse.status,
    headers: respHeaders,
  });
}

async function handleGetImage(request, env, filename, ctx) {
  if (!SAFE_IMAGE_NAME.test(filename)) {
    return jsonError(400, "invalid_image_name", "Tên file ảnh không hợp lệ.");
  }

  if (env.IMAGES_BUCKET) {
    const cache = request.method === "GET" ? edgeCache() : null;
    const cacheKey = cache ? new Request(request.url, { method: "GET" }) : null;
    if (cache && cacheKey) {
      const cached = await cache.match(cacheKey);
      if (cached) return cached;
    }

    const key = `generated/${filename}`;
    const obj = await env.IMAGES_BUCKET.get(key);
    if (!obj) {
      return jsonError(404, "image_not_found", "Ảnh không tồn tại hoặc đã hết hạn.");
    }
    const nowSec = Math.floor(Date.now() / 1000);
    const expiresAt = Number(obj.customMetadata?.["expires-at"] || "0");
    if (expiresAt > 0 && expiresAt <= nowSec) {
      await env.IMAGES_BUCKET.delete(key);
      return jsonError(404, "image_expired", "Ảnh tạm đã hết hạn TTL.");
    }
    const maxAge = expiresAt > nowSec ? Math.min(300, expiresAt - nowSec) : 300;
    const resp = new Response(request.method === "HEAD" ? null : obj.body, {
      status: 200,
      headers: {
        "Content-Type": obj.httpMetadata?.contentType || "image/png",
        "Cache-Control": `public, max-age=${maxAge}, immutable`,
        "X-Content-Type-Options": "nosniff",
        "Content-Length": String(obj.size),
        "Access-Control-Allow-Origin": "*",
      },
    });
    if (cache && cacheKey) {
      const putTask = cache.put(cacheKey, resp.clone());
      if (ctx && typeof ctx.waitUntil === "function") ctx.waitUntil(putTask);
    }
    return resp;
  }

  return forwardToVps(request, env, `/images/${filename}`, null, ctx);
}

function decodeBase64Url(str) {
  const b64 = str.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((str.length + 3) % 4);
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function parseDnsQuestion(wire) {
  if (!(wire instanceof Uint8Array) || wire.length < 17) return null;
  let offset = 12;
  const labels = [];
  while (offset < wire.length) {
    const len = wire[offset++];
    if (len === 0) break;
    if (len > 63 || offset + len > wire.length) return null;
    labels.push(new TextDecoder().decode(wire.subarray(offset, offset + len)).toLowerCase());
    offset += len;
  }
  if (offset + 4 > wire.length || labels.length === 0) return null;
  return { qname: labels.join("."), questionEnd: offset + 4 };
}

function buildNxdomainResponse(wire, questionEnd) {
  const resp = new Uint8Array(questionEnd);
  resp.set(wire.subarray(0, questionEnd), 0);
  resp[2] = 0x80 | (wire[2] & 0x01);
  resp[3] = 0x83; // RA=1, RCODE=3 (NXDOMAIN)
  resp[4] = 0;
  resp[5] = 1; // QDCOUNT = 1
  resp[6] = 0;
  resp[7] = 0; // ANCOUNT = 0
  resp[8] = 0;
  resp[9] = 0;
  resp[10] = 0;
  resp[11] = 0;
  return resp;
}

function buildMobileConfigXml(serverOrigin) {
  return `<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>PayloadContent</key>
  <array>
    <dict>
      <key>DNSSettings</key>
      <dict>
        <key>DNSProtocol</key>
        <string>HTTPS</string>
        <key>ServerURL</key>
        <string>${serverOrigin}/dns-query</string>
        <key>SupplementalMatchDomains</key>
        <array>
          <string>api.revenuecat.com</string>
          <string>api.rc-backup.com</string>
          <string>firebaseremoteconfig.googleapis.com</string>
          <string>firebaseremoteconfigrealtime.googleapis.com</string>
        </array>
      </dict>
      <key>PayloadDescription</key>
      <string>DNS chống thu hồi Locket Gold qua Cloudflare DoH 24/7 (KHON).</string>
      <key>PayloadDisplayName</key>
      <string>KHON Anti-Revoke DNS</string>
      <key>PayloadIdentifier</key>
      <string>com.khon.dns.antirevoke</string>
      <key>PayloadType</key>
      <string>com.apple.dnsSettings.managed</string>
      <key>PayloadUUID</key>
      <string>A168B2C0-9F4A-4D88-B2C1-000000000002</string>
      <key>PayloadVersion</key>
      <integer>1</integer>
      <key>ProhibitDisablement</key>
      <false/>
    </dict>
  </array>
  <key>PayloadDescription</key>
  <string>Hồ sơ DNS chống thu hồi Locket Gold &amp; Remote Config cho KHON.</string>
  <key>PayloadDisplayName</key>
  <string>KHON Anti-Revoke DNS 👑</string>
  <key>PayloadIdentifier</key>
  <string>com.khon.profile.dns</string>
  <key>PayloadOrganization</key>
  <string>KHON</string>
  <key>PayloadRemovalDisallowed</key>
  <false/>
  <key>PayloadType</key>
  <string>Configuration</string>
  <key>PayloadUUID</key>
  <string>A168B2C0-9F4A-4D88-B2C1-000000000001</string>
  <key>PayloadVersion</key>
  <integer>1</integer>
</dict>
</plist>`;
}

function renderPortalHtml(origin) {
  const rawModule = `${GITHUB_RAW_BASE}/khon.module`;
  const srInstall = `shadowrocket://install?module=${encodeURIComponent(rawModule)}`;
  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>Khon • Cổng Cài Đặt &amp; Tiện Ích</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root{
      color-scheme:dark;
      --bg:#060913;
      --surface:rgba(17,24,39,.72);
      --surface-2:rgba(15,23,42,.9);
      --border:rgba(255,255,255,.09);
      --border-gold:rgba(245,158,11,.35);
      --text:#f8fafc;
      --muted:#94a3b8;
      --gold:#fbbf24;
      --gold-deep:#d97706;
      --blue:#3b82f6;
      --green:#10b981;
    }
    *{box-sizing:border-box}
    body{
      margin:0;
      min-height:100dvh;
      font-family:"Plus Jakarta Sans",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
      background:
        radial-gradient(640px circle at 15% -5%, rgba(245,158,11,.16), transparent 60%),
        radial-gradient(580px circle at 95% 15%, rgba(59,130,246,.14), transparent 55%),
        var(--bg);
      color:var(--text);
      padding:20px 16px 40px;
      line-height:1.55;
      -webkit-font-smoothing:antialiased;
    }
    .wrap{max-width:540px;margin:8px auto;display:grid;gap:14px}
    .card{
      background:var(--surface);
      backdrop-filter:blur(20px);
      -webkit-backdrop-filter:blur(20px);
      border:1px solid var(--border);
      border-radius:24px;
      padding:24px;
      box-shadow:0 24px 48px rgba(0,0,0,.45), inset 0 1px 0 rgba(255,255,255,.06);
    }
    .top-bar{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:16px;flex-wrap:wrap}
    .brand-pill{
      display:inline-flex;align-items:center;gap:7px;
      padding:5px 11px;border-radius:999px;
      background:rgba(245,158,11,.12);border:1px solid var(--border-gold);
      color:var(--gold);font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;
    }
    .status-pill{
      display:inline-flex;align-items:center;gap:7px;
      padding:5px 11px;border-radius:999px;
      background:rgba(15,23,42,.85);border:1px solid var(--border);
      color:var(--muted);font-size:12px;font-weight:600;
    }
    .dot{width:8px;height:8px;border-radius:50%;background:#64748b;box-shadow:0 0 0 3px rgba(100,116,139,.2);transition:all .25s}
    .dot.ok{background:var(--green);box-shadow:0 0 0 3px rgba(16,185,129,.22)}
    .dot.err{background:#ef4444;box-shadow:0 0 0 3px rgba(239,68,68,.22)}
    h1{
      margin:0 0 6px;font-size:26px;font-weight:800;letter-spacing:-.02em;
      background:linear-gradient(135deg,#fff 25%,#fde68a 100%);
      -webkit-background-clip:text;-webkit-text-fill-color:transparent;
    }
    .sub{margin:0 0 20px;color:var(--muted);font-size:14px}
    .actions{display:grid;gap:10px}
    .btn{
      display:inline-flex;align-items:center;justify-content:center;gap:9px;
      width:100%;min-height:48px;padding:12px 16px;border-radius:14px;
      font-family:inherit;font-size:14.5px;font-weight:700;text-decoration:none;
      border:1px solid transparent;cursor:pointer;
      transition:transform .16s ease, box-shadow .16s ease, background .16s ease, border-color .16s ease;
    }
    .btn:active{transform:scale(.985)}
    .btn svg{width:18px;height:18px;flex-shrink:0}
    .btn-primary{
      background:linear-gradient(135deg,#fbbf24 0%,#d97706 100%);
      color:#090d16;box-shadow:0 10px 24px rgba(245,158,11,.24);
    }
    .btn-primary:hover{box-shadow:0 14px 28px rgba(245,158,11,.34);transform:translateY(-1px)}
    .btn-sr{
      background:linear-gradient(135deg,#3b82f6 0%,#1d4ed8 100%);
      color:#fff;box-shadow:0 10px 24px rgba(37,99,235,.22);
    }
    .btn-sr:hover{box-shadow:0 14px 28px rgba(37,99,235,.32);transform:translateY(-1px)}
    .grid-2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
    .btn-ghost{
      background:var(--surface-2);color:#e2e8f0;border-color:var(--border);font-size:13.5px;font-weight:600;
    }
    .btn-ghost:hover{border-color:rgba(255,255,255,.22);background:rgba(30,41,59,.95)}
    .url-box{
      margin-top:16px;background:rgba(6,9,19,.75);border:1px solid var(--border);
      border-radius:14px;padding:12px 14px;
    }
    .url-label{display:flex;align-items:center;justify-content:space-between;font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px}
    .url-code{display:block;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#93c5fd;word-break:break-all}
    .tags{display:flex;flex-wrap:wrap;gap:6px;margin-top:14px}
    .tag{font-size:11.5px;font-weight:600;padding:4px 10px;border-radius:999px;background:rgba(255,255,255,.04);border:1px solid var(--border);color:#cbd5e1}
    .steps{display:grid;gap:10px;margin-top:4px}
    .step{display:flex;gap:12px;align-items:flex-start;padding:10px 12px;border-radius:14px;background:rgba(6,9,19,.55);border:1px solid rgba(255,255,255,.05)}
    .num{
      width:26px;height:26px;border-radius:8px;flex-shrink:0;
      display:grid;place-items:center;font-size:12px;font-weight:800;
      background:rgba(245,158,11,.14);color:var(--gold);border:1px solid var(--border-gold);
    }
    .step-txt{font-size:13.5px;color:#cbd5e1}
    .step-txt b{color:#fff}
    .section-title{margin:0 0 12px;font-size:14px;font-weight:700;color:#fff;display:flex;align-items:center;gap:8px}
    .foot{text-align:center;font-size:12px;color:#64748b;margin-top:4px}
    @media (max-width:440px){.grid-2{grid-template-columns:1fr}}
    @media (prefers-reduced-motion:reduce){.btn,.dot{transition:none}}
  </style>
</head>
<body>
  <main class="wrap">
    <section class="card">
      <div class="top-bar">
        <span class="brand-pill">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M5 16L3 5l5.5 5L12 4l3.5 6L21 5l-2 11H5zm14 3c0 .6-.4 1-1 1H6c-.6 0-1-.4-1-1v-1h14v1z"/></svg>
          KHON Gateway
        </span>
        <span class="status-pill" id="gwStatus">
          <span class="dot" id="gwDot"></span>
          <span id="gwText">Đang kiểm tra máy chủ...</span>
        </span>
      </div>

      <h1>Khon Camera &amp; AI</h1>
      <p class="sub">Cổng cài đặt DNS bảo vệ kết nối 24/7 và Module mở rộng toàn bộ tính năng hệ thống.</p>

      <div class="actions">
        <a class="btn btn-primary" href="/Khon_AntiRevoke.mobileconfig">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>
          1. Tải DNS Chống Thu Hồi (.mobileconfig)
        </a>

        <a class="btn btn-sr" href="${srInstall}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z"/><path d="m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/></svg>
          2. Thêm nhanh vào Shadowrocket
        </a>

        <div class="grid-2">
          <a class="btn btn-ghost" href="/khon.module?download=1">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
            Tải khon.module
          </a>
          <button class="btn btn-ghost" id="copyBtn" type="button" onclick="copyMod()">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
            <span id="copyTxt">Sao chép link</span>
          </button>
        </div>
      </div>

      <div class="url-box">
        <div class="url-label">
          <span>URL Module Chính Thức</span>
          <span>Raw GitHub</span>
        </div>
        <code class="url-code">${rawModule}</code>
      </div>

      <div class="tags">
        <span class="tag">Photobooth 1–4 Ảnh</span>
        <span class="tag">AI Filter &amp; Giải Bài</span>
        <span class="tag">Bói Toán Vui</span>
        <span class="tag">Kho Quote &amp; Breaking News</span>
        <span class="tag">Custom Captions</span>
        <span class="tag">DNS Anti-Revoke DoH</span>
      </div>
    </section>

    <section class="card">
      <h2 class="section-title">Hướng dẫn cài đặt nhanh trên iPhone (Safari)</h2>
      <div class="steps">
        <div class="step">
          <span class="num">01</span>
          <div class="step-txt">Bấm <b>Tải DNS Chống Thu Hồi</b> → chọn <b>Cho phép</b>, sau đó vào <b>Cài đặt → Đã tải về hồ sơ → Cài đặt</b>.</div>
        </div>
        <div class="step">
          <span class="num">02</span>
          <div class="step-txt">Bấm <b>Thêm nhanh vào Shadowrocket</b> (hoặc dán URL module vào mục Modules).</div>
        </div>
        <div class="step">
          <span class="num">03</span>
          <div class="step-txt">Bật <b>Giải mã HTTPS (HTTPS Decryption)</b> và tin cậy chứng chỉ Shadowrocket trong <b>Cài đặt chung → Giới thiệu</b>.</div>
        </div>
        <div class="step">
          <span class="num">04</span>
          <div class="step-txt">Khi cần cập nhật cấu hình mới: tạm chuyển DNS về <b>Tự động</b>, bật VPN mở ứng dụng rồi bật lại DNS.</div>
        </div>
      </div>
    </section>

    <p class="foot">KHON Edge Gateway • Powered by Cloudflare Workers</p>
  </main>

  <script>
    function copyMod(){
      const btn = document.getElementById("copyTxt");
      navigator.clipboard.writeText("${rawModule}").then(() => {
        btn.textContent = "Đã sao chép!";
        setTimeout(() => { btn.textContent = "Sao chép link"; }, 2000);
      });
    }
    fetch("/health").then(r => r.json()).then(d => {
      const dot = document.getElementById("gwDot");
      const txt = document.getElementById("gwText");
      if(d && d.ok){
        dot.className = "dot ok";
        txt.textContent = "Online • " + (d.templateCount || 0) + " khung • AI " + ((d.aiProviders && d.aiProviders.length) ? "sẵn sàng" : "tắt");
      } else {
        dot.className = "dot err";
        txt.textContent = "Backend đang khởi động...";
      }
    }).catch(() => {
      document.getElementById("gwDot").className = "dot err";
      document.getElementById("gwText").textContent = "Không kết nối được Backend";
    });
  </script>
</body>
</html>`;
}

async function handleDnsQuery(request, url) {
  const accept = (request.headers.get("Accept") || "").toLowerCase();
  const ctype = (request.headers.get("Content-Type") || "").toLowerCase();
  const dnsParam = url.searchParams.get("dns");
  const isDoH =
    (request.method === "GET" && Boolean(dnsParam)) ||
    (request.method === "POST" && ctype.includes("application/dns-message")) ||
    accept.includes("application/dns-message");

  if (!isDoH && request.method === "GET") {
    return new Response(renderPortalHtml(url.origin), {
      status: 200,
      headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
    });
  }

  let wire;
  try {
    if (request.method === "GET" && dnsParam) {
      wire = decodeBase64Url(dnsParam);
    } else if (request.method === "POST") {
      wire = new Uint8Array(await request.arrayBuffer());
    } else {
      return jsonError(400, "invalid_dns_query", "Thiếu truy vấn DoH hợp lệ.");
    }
  } catch {
    return jsonError(400, "invalid_dns_query", "Không giải mã được truy vấn DoH.");
  }

  const parsed = parseDnsQuestion(wire);
  if (parsed && ANTI_REVOKE_DOMAINS.has(parsed.qname)) {
    return new Response(buildNxdomainResponse(wire, parsed.questionEnd), {
      status: 200,
      headers: {
        "Content-Type": "application/dns-message",
        "Cache-Control": "no-store",
      },
    });
  }

  const upstreamUrl =
    request.method === "GET"
      ? `https://cloudflare-dns.com/dns-query?dns=${encodeURIComponent(dnsParam)}`
      : "https://cloudflare-dns.com/dns-query";
  return fetch(upstreamUrl, {
    method: request.method,
    headers: {
      Accept: "application/dns-message",
      ...(request.method === "POST" ? { "Content-Type": "application/dns-message" } : {}),
    },
    body: request.method === "POST" ? wire : undefined,
  });
}

const CAPTION_MAX_BODY_BYTES = 5 * 1024 * 1024;
let lastCaptionShape = null;
const CAPTION_QUOTES = [
  { quote: "Muốn lương 10.000 USD, hãy tắt điện thoại đi và bớt hóng các bình luận trên mạng xã hội.", author: "Hoàng Nam Tiến" },
  { quote: "Muốn ngồi ở vị trí không ai ngồi được thì phải chịu được cảm giác không ai chịu được.", author: "Sơn Tùng M-TP" },
  { quote: "Khác biệt hay là chết.", author: "Đặng Lê Nguyên Vũ" },
  { quote: "Làm gì cũng phải làm đến nơi đến chốn, đã không làm thì thôi, đã làm phải đứng đầu.", author: "Phạm Nhật Vượng" },
  { quote: "Đừng làm việc chăm chỉ, hãy làm việc thông minh.", author: "Shark Thái Vân Linh" },
  { quote: "Áp lực tạo nên kim cương.", author: "Nguyễn Thúc Thùy Tiên" },
  { quote: "Stay hungry, stay foolish.", author: "Steve Jobs" },
  { quote: "Sống trong đời sống cần có một tấm lòng, để làm gì em biết không? Để gió cuốn đi.", author: "Trịnh Công Sơn" },
  { quote: "Đừng cố gắng trở thành bản sao của bất kỳ ai, hãy là phiên bản tốt nhất của chính mình.", author: "Hà Anh Tuấn" },
  { quote: "Mỗi ngày tôi chọn một niềm vui, chọn những bông hoa và những nụ cười.", author: "Trịnh Công Sơn" },
  { quote: "Độc thân không phải là ế, mà là đang chờ người tử tế để yêu.", author: "Bích Phương" },
  { quote: "Yêu nhau không phải là nhìn nhau, mà là cùng nhau nhìn về một hướng.", author: "Antoine de Saint-Exupéry" },
  { quote: "Bình yên nhất là khi không còn muốn hơn thua với cuộc đời.", author: "Hồ Ngọc Hà" },
  { quote: "Cứ đi rồi sẽ đến, cứ gõ cửa rồi cửa sẽ mở.", author: "Khánh Vy" },
  { quote: "Mình thích thì mình làm thôi.", author: "Sơn Tùng M-TP" },
  { quote: "Trên đời này cái quái gì cũng có thể xảy ra.", author: "Mai Ngô" },
];
const CAPTION_NEWS = [
  { headline: "CẢNH BÁO: PHÁT HIỆN NGƯỜI QUÁ XINH ĐANG XEM LOCKET", subtext: "Đề nghị thả tim ngay lập tức", category: "BREAKING NEWS" },
  { headline: "TIN KHẨN: ĐỘ HỢP ĐI CÀ PHÊ HÔM NAY ĐẠT 100%", subtext: "Lên đồ ra phố ngay thôi", category: "LIVE NOW" },
  { headline: "BẢN TIN TRƯA: TÀI KHOẢN ĐANG THÈM TRÀ SỮA CẤP ĐỘ 5", subtext: "Cần một ly full topping giải cứu", category: "TIN NÓNG" },
  { headline: "THÔNG BÁO KHẨN: PIN NGƯỜI DÙNG CÒN 1%, CẦN NẠP MOOD", subtext: "Gửi ngay một tấm ảnh đáng yêu", category: "LIVE NOW" },
  { headline: "TIN ĐỘC QUYỀN: BẠN THÂN VỪA LƯU ẢNH DÌM CỦA BẠN", subtext: "Tỷ lệ đăng lên story rất cao", category: "BREAKING NEWS" },
  { headline: "CẬP NHẬT TRỰC TIẾP: ĐANG BẬN TƯƠNG TƯ AI ĐÓ", subtext: "Tín hiệu bật đèn xanh 99%", category: "LIVE NOW" },
  { headline: "KHẨN CẤP: NÃO ĐÃ NGHỈ LÀM NHƯNG TAY VẪN ONLINE", subtext: "Chế độ sinh tồn bằng cà phê sữa", category: "BREAKING NEWS" },
  { headline: "PHÁT HIỆN ĐỘNG CHẤN: HÔM NAY TỰ DƯNG ĐẸP BẤT THƯỜNG", subtext: "Không chụp 100 tấm là có lỗi với cam", category: "LIVE NOW" },
  { headline: "TIN VỈA HÈ: VÍ TIỀN ĐANG BÁO ĐỘNG ĐỎ CUỐI THÁNG", subtext: "Ai mời đi ăn là đi liền không suy nghĩ", category: "TIN NÓNG" },
  { headline: "TRỰC TIẾP: DEADLINE ĐANG CHẠY TỚI VỚI VẬN TỐC ÁNH SÁNG", subtext: "Tâm bất biến giữa dòng đời vạn biến", category: "LIVE NOW" },
  { headline: "CẢNH BÁO ĐỎ: MỨC ĐỘ DELULU ĐÃ VƯỢT NGƯỠNG CHO PHÉP", subtext: "Người ấy rep tin nhắn một cái là cười cả ngày", category: "BREAKING NEWS" },
  { headline: "TIN NÓNG: NHIỆT ĐỘ THỜI TIẾT NÓNG KHÔNG BẰNG VISUAL NÀY", subtext: "Cảnh báo chói mắt khi xem ảnh", category: "TIN NÓNG" },
  { headline: "CẬP NHẬT NHANH: TRẠNG THÁI HIỆN TẠI LÀ ĐANG CHILL HẾT NẤC", subtext: "Không nhận áp lực, chỉ nhận trà sữa", category: "LIVE NOW" },
  { headline: "THÔNG CÁO BÁO CHÍ: TỪ NAY CHỈ SỐNG LOWKEY VÀ XINH ĐẸP", subtext: "Ai hỏi thì bảo đang bận tỏa sáng", category: "BREAKING NEWS" },
];

async function handleGenerateCaption(request) {
  if (request.method !== "POST" && request.method !== "GET") {
    return jsonError(405, "method_not_allowed", "Chỉ hỗ trợ GET/POST cho /generateCaption.");
  }
  let raw = "";
  if (request.method === "POST") {
    const clen = Number(request.headers.get("Content-Length") || "0");
    if (clen > CAPTION_MAX_BODY_BYTES) {
      return jsonError(413, "request_too_large", "Payload vượt quá giới hạn 5MB.");
    }
    raw = await request.text();
    if (raw.length > CAPTION_MAX_BODY_BYTES) {
      return jsonError(413, "request_too_large", "Payload vượt quá giới hạn 5MB.");
    }
  } else {
    raw = new URL(request.url).search || "";
  }

  let parsed = {};
  try {
    parsed = raw ? JSON.parse(raw) : {};
  } catch {
    parsed = {};
  }
  const d = parsed && parsed.data && typeof parsed.data === "object" ? parsed.data : parsed;
  const isNews = /breaking[_ -]*news|live[_ -]*now|tin nóng|headline/i.test(raw);
  const pickedQuote = CAPTION_QUOTES[Math.floor(Math.random() * CAPTION_QUOTES.length)];
  const pickedNews = CAPTION_NEWS[Math.floor(Math.random() * CAPTION_NEWS.length)];

  const defaultVal = (key, schema) => {
    if (schema && Array.isArray(schema.enum) && schema.enum.length) return schema.enum[0];
    if (schema && (schema.type === "integer" || schema.type === "number")) return 100;
    if (schema && schema.type === "boolean") return true;
    if (key === "category") return pickedNews.category;
    if (/^(author|author_name|attribution|source)$/i.test(key)) return pickedQuote.author;
    if (/^(subtext|subtitle|description|detail)$/i.test(key)) return isNews ? pickedNews.subtext : pickedQuote.author;
    if (/^(headline|title)$/i.test(key)) return isNews ? pickedNews.headline : pickedQuote.quote;
    return isNews ? pickedNews.headline : pickedQuote.quote;
  };

  const buildFromSchema = (s, key) => {
    if (!s || typeof s !== "object") return defaultVal(key, null);
    if (s.type === "array") {
      const minItems = Number(s.minItems && s.minItems.value !== undefined ? s.minItems.value : s.minItems) || 1;
      const count = Math.max(1, Math.min(minItems, 3));
      return Array.from({ length: count }, () => buildFromSchema(s.items || { type: "string" }, key));
    }
    if (s.type === "object" || (s.properties && typeof s.properties === "object")) {
      const out = {};
      for (const [k, v] of Object.entries(s.properties || {})) {
        out[k] = buildFromSchema(v, k);
      }
      return out;
    }
    return defaultVal(key, s);
  };

  const fmt = d && (d.response_format || d.responseFormat);
  const nested = fmt && typeof fmt === "object" ? fmt.json_schema || fmt : null;
  const hasSchema = Boolean(nested && nested.schema && typeof nested.schema === "object");
  const schemaBuilt = hasSchema ? buildFromSchema(nested.schema, "caption") : null;
  const captionValue = hasSchema
    ? JSON.stringify(schemaBuilt)
    : isNews
      ? pickedNews.headline
      : pickedQuote.quote;

  const dataPayload =
    schemaBuilt && typeof schemaBuilt === "object" && !Array.isArray(schemaBuilt)
      ? { ...schemaBuilt, caption: captionValue, text: captionValue }
      : isNews
        ? {
            caption: captionValue,
            text: captionValue,
            headline: pickedNews.headline,
            subtext: pickedNews.subtext,
            category: pickedNews.category,
          }
        : {
            caption: captionValue,
            text: captionValue,
            quote: pickedQuote.quote,
            author: pickedQuote.author,
          };

  const wantsStream = /text\/event-stream/i.test(request.headers.get("Accept") || "");
  lastCaptionShape = {
    ts: new Date().toISOString(),
    accept: request.headers.get("Accept") || "",
    contentType: request.headers.get("Content-Type") || "",
    bodyLength: raw.length,
    topKeys: parsed && typeof parsed === "object" ? Object.keys(parsed).slice(0, 20) : [],
    dataKeys: d && typeof d === "object" ? Object.keys(d).slice(0, 20) : [],
    hasSchema,
    schemaProps:
      hasSchema && nested.schema.properties && typeof nested.schema.properties === "object"
        ? Object.keys(nested.schema.properties).slice(0, 20)
        : [],
    isNews,
    wantsStream,
  };

  const resultObj = {
    status: 200,
    caption: captionValue,
    text: captionValue,
    quote: pickedQuote.quote,
    author: pickedQuote.author,
    headline: pickedNews.headline,
    subtext: pickedNews.subtext,
    category: pickedNews.category,
    data: dataPayload,
  };
  const payload = JSON.stringify({
    status: 200,
    caption: captionValue,
    text: captionValue,
    quote: pickedQuote.quote,
    author: pickedQuote.author,
    data: dataPayload,
    result: resultObj,
  });
  return new Response(wantsStream ? `data: ${payload}\n\n` : payload, {
    status: 200,
    headers: {
      "Content-Type": wantsStream ? "text/event-stream; charset=utf-8" : "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "Access-Control-Allow-Origin": "*",
    },
  });
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, POST, HEAD, OPTIONS",
          "Access-Control-Allow-Headers":
            "Content-Type, Authorization, X-Khon-Token, X-Khon-Request-Id, X-Khon-Capture-Id, X-Khon-Shot-Index, X-Khon-Filter-Id, X-Khon-Prompt, X-Chunn-Request-Id, X-Chunn-Capture-Id, X-Chunn-Shot-Index, X-Chunn-Filter-Id, X-Chunn-Prompt",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    if ((path === "/" || path === "/install") && request.method === "GET") {
      return new Response(renderPortalHtml(url.origin), {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if (path === "/dns-query" && (request.method === "GET" || request.method === "POST")) {
      return handleDnsQuery(request, url);
    }

    if ((path === "/Khon_AntiRevoke.mobileconfig" || path === "/dns.mobileconfig") && request.method === "GET") {
      return new Response(buildMobileConfigXml(url.origin), {
        status: 200,
        headers: {
          "Content-Type": "application/x-apple-aspen-config",
          "Content-Disposition": 'attachment; filename="Khon_AntiRevoke.mobileconfig"',
          "Cache-Control": "no-store",
        },
      });
    }

    if ((path === "/khon.module" || path === "/khon.sgmodule") && request.method === "GET") {
      const upstream = await fetch(`${GITHUB_RAW_BASE}${path}`);
      if (!upstream.ok) {
        return jsonError(502, "module_fetch_failed", "Không tải được file module từ GitHub.");
      }
      const headers = new Headers({
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "public, max-age=120",
      });
      if (url.searchParams.get("download") === "1") {
        headers.set("Content-Disposition", `attachment; filename="${path.slice(1)}"`);
      }
      return new Response(upstream.body, { status: 200, headers });
    }

    if (path === "/health" && request.method === "GET") {
      return forwardToVps(request, env, "/health", null, ctx);
    }

    if (path === "/debug/caption-shape" && request.method === "GET") {
      return new Response(JSON.stringify({ ok: true, lastCaptionShape }), {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if ((path.startsWith("/images/") || path.startsWith("/pb-result/")) && (request.method === "GET" || request.method === "HEAD")) {
      const prefix = path.startsWith("/images/") ? "/images/" : "/pb-result/";
      const filename = path.slice(prefix.length);
      return handleGetImage(request, env, filename, ctx);
    }

    if (!verifyClientAuth(request, env)) {
      return jsonError(401, "unauthorized", "Token truy cập API Gateway không hợp lệ.");
    }

    if (path === "/generateCaption") {
      return handleGenerateCaption(request);
    }

    const allowedRoutes = [
      "/v1/presets",
      "/v1/camera/config",
      "/v1/camera/catalog",
      "/v1/camera/process",
      "/v1/images/compose",
      "/v1/images/filter",
      "/v1/images/edit",
      "/v1/sessions",
      "/generateFilteredImage",
    ];
    const isAllowed = allowedRoutes.includes(path) || path.startsWith("/v1/sessions/");
    if (!isAllowed) {
      return jsonError(404, "not_found", "Endpoint không tồn tại trên API Gateway.");
    }

    let bodyBuffer = null;
    if (request.method === "POST") {
      const clen = Number(request.headers.get("Content-Length") || "0");
      if (clen > MAX_BODY_BYTES) {
        return jsonError(413, "request_too_large", "Payload vượt quá giới hạn 64KB.");
      }
      bodyBuffer = await request.arrayBuffer();
      if (bodyBuffer.byteLength > MAX_BODY_BYTES) {
        return jsonError(413, "request_too_large", "Payload vượt quá giới hạn 64KB.");
      }
    }

    return forwardToVps(request, env, `${path}${url.search}`, bodyBuffer, ctx);
  },

  async scheduled(event, env, ctx) {
    const vpsOrigin = (env.VPS_ORIGIN || "").trim().replace(/\/+$/, "");
    if (!vpsOrigin) return;
    ctx.waitUntil(
      fetch(`${vpsOrigin}/health`, {
        method: "GET",
        signal: AbortSignal.timeout(15000),
      }).catch(() => {})
    );
  },
};
