/**
 * KHON API Gateway — Cloudflare Worker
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
    "X-Khon-Locket-User",
    "X-Khon-Locket-Uid",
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
      <string>DNS chống thu hồi Lốc két gôn qua Cloudflare DoH 24/7 (KHON).</string>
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
  <string>Hồ sơ DNS chống thu hồi Lốc két gôn &amp; Remote Config cho KHON.</string>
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
  const avatarUrl = "https://i.postimg.cc/D0hvWHdj/khon16.png";
  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
  <title>Khon • Lốc két gôn, Photobooth &amp; AI</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <style>
    :root{
      color-scheme:light;
      --bg:linear-gradient(160deg,#fefce8 0%,#eff6ff 48%,#fdf2f8 100%);
      --surface:rgba(255,255,255,.88);
      --surface-2:rgba(248,250,252,.96);
      --border:rgba(15,23,42,.08);
      --border-gold:rgba(245,158,11,.45);
      --text:#0f172a;
      --muted:#475569;
      --gold:#d97706;
      --gold-deep:#b45309;
      --blue:#2563eb;
      --green:#059669;
      --pink:#db2777;
    }
    *{box-sizing:border-box}
    html{scroll-behavior:smooth}
    body{
      margin:0;
      min-height:100dvh;
      font-family:"Plus Jakarta Sans",-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
      background:var(--bg);
      color:var(--text);
      padding:0 16px 56px;
      line-height:1.58;
      -webkit-font-smoothing:antialiased;
      overflow-x:hidden;
    }
    .bg-orbs{position:fixed;inset:0;pointer-events:none;z-index:-1;overflow:hidden}
    .orb{position:absolute;border-radius:50%;filter:blur(70px);opacity:.65;animation:floatOrb 12s ease-in-out infinite alternate}
    .orb-1{width:380px;height:380px;background:rgba(251,191,36,.32);top:-90px;left:-90px}
    .orb-2{width:340px;height:340px;background:rgba(56,189,248,.28);top:22%;right:-110px;animation-delay:-5s}
    .orb-3{width:320px;height:320px;background:rgba(244,114,182,.24);bottom:-80px;left:20%;animation-delay:-9s}
    @keyframes floatOrb{
      0%{transform:translate3d(0,0,0) scale(1)}
      100%{transform:translate3d(24px,32px,0) scale(1.08)}
    }
    .nav{
      position:sticky;top:10px;z-index:20;
      max-width:820px;margin:12px auto 18px;
      padding:10px 14px;border-radius:18px;
      background:rgba(255,255,255,.84);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
      border:1px solid var(--border);box-shadow:0 10px 30px rgba(15,23,42,.08);
      display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;
    }
    .nav-brand{display:flex;align-items:center;gap:10px;text-decoration:none;color:#0f172a;font-weight:800;font-size:15px}
    .nav-avatar{width:32px;height:32px;border-radius:50%;object-fit:cover;border:2px solid #f59e0b;box-shadow:0 4px 12px rgba(245,158,11,.28)}
    .nav-links{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
    .nav-links a{
      color:#334155;text-decoration:none;font-size:12.5px;font-weight:700;
      padding:6px 10px;border-radius:10px;transition:background .18s,color .18s;
    }
    .nav-links a:hover{background:rgba(37,99,235,.08);color:#1d4ed8}
    .wrap{max-width:820px;margin:0 auto;display:grid;gap:20px}
    .card{
      background:var(--surface);
      backdrop-filter:blur(22px);-webkit-backdrop-filter:blur(22px);
      border:1px solid var(--border);
      border-radius:26px;padding:26px;
      box-shadow:0 18px 42px rgba(15,23,42,.08), inset 0 1px 0 rgba(255,255,255,.9);
      opacity:0;transform:translateY(14px);
      transition:opacity .55s ease,transform .55s ease,border-color .25s ease;
    }
    .card.is-visible{opacity:1;transform:translateY(0)}
    .hero-top{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:18px;flex-wrap:wrap}
    .brand-pill{
      display:inline-flex;align-items:center;gap:7px;padding:6px 12px;border-radius:999px;
      background:rgba(245,158,11,.14);border:1px solid var(--border-gold);
      color:#b45309;font-size:12px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;
    }
    .status-pill{
      display:inline-flex;align-items:center;gap:8px;padding:6px 12px;border-radius:999px;
      background:#f8fafc;border:1px solid var(--border);
      color:#334155;font-size:12px;font-weight:600;
    }
    .dot{width:8px;height:8px;border-radius:50%;background:#94a3b8;box-shadow:0 0 0 3px rgba(148,163,184,.2);transition:all .25s}
    .dot.ok{background:var(--green);box-shadow:0 0 0 4px rgba(16,185,129,.22);animation:pulseDot 2s infinite}
    .dot.err{background:#ef4444;box-shadow:0 0 0 3px rgba(239,68,68,.22)}
    @keyframes pulseDot{0%,100%{box-shadow:0 0 0 3px rgba(16,185,129,.24)}50%{box-shadow:0 0 0 7px rgba(16,185,129,.06)}}
    .hero-profile{display:flex;align-items:center;gap:18px;margin-bottom:18px;flex-wrap:wrap}
    .avatar-ring{
      position:relative;width:82px;height:82px;border-radius:24px;padding:3px;flex-shrink:0;
      background:linear-gradient(135deg,#fde68a,#f59e0b,#ec4899,#3b82f6);
      background-size:220% 220%;animation:gradShift 5s ease infinite;
      box-shadow:0 12px 28px rgba(245,158,11,.24);
    }
    @keyframes gradShift{0%{background-position:0% 50%}50%{background-position:100% 50%}100%{background-position:0% 50%}}
    .avatar-ring img{width:100%;height:100%;border-radius:21px;object-fit:cover;display:block;background:#fff}
    .verified-badge{
      position:absolute;right:-5px;bottom:-5px;width:24px;height:24px;border-radius:50%;
      background:#1d9bf0;color:#fff;display:grid;place-items:center;border:2px solid #fff;
      font-size:12px;font-weight:800;box-shadow:0 4px 10px rgba(29,155,240,.35);
    }
    h1{
      margin:0 0 6px;font-size:clamp(24px,4vw,32px);font-weight:800;letter-spacing:-.025em;
      background:linear-gradient(135deg,#0f172a 15%,#b45309 65%,#db2777 100%);
      -webkit-background-clip:text;-webkit-text-fill-color:transparent;
    }
    .sub{margin:0;color:var(--muted);font-size:14.5px;max-width:560px}
    .actions{display:grid;gap:10px;margin-top:18px}
    .btn{
      position:relative;overflow:hidden;
      display:inline-flex;align-items:center;justify-content:center;gap:9px;
      width:100%;min-height:48px;padding:12px 16px;border-radius:14px;
      font-family:inherit;font-size:14.5px;font-weight:700;text-decoration:none;
      border:1px solid transparent;cursor:pointer;
      transition:transform .16s ease, box-shadow .16s ease, background .16s ease, border-color .16s ease;
    }
    .btn:active{transform:scale(.985)}
    .btn svg{width:18px;height:18px;flex-shrink:0}
    .btn-primary{
      background:linear-gradient(135deg,#fbbf24 0%,#f59e0b 100%);
      color:#0f172a;box-shadow:0 10px 24px rgba(245,158,11,.28);
    }
    .btn-primary::after{
      content:"";position:absolute;inset:0;transform:translateX(-100%);
      background:linear-gradient(90deg,transparent,rgba(255,255,255,.45),transparent);
      animation:shimmer 3.2s infinite;
    }
    @keyframes shimmer{0%{transform:translateX(-100%)}45%,100%{transform:translateX(100%)}}
    .btn-primary:hover{box-shadow:0 14px 30px rgba(245,158,11,.38);transform:translateY(-1px)}
    .btn-sr{
      background:linear-gradient(135deg,#3b82f6 0%,#2563eb 100%);
      color:#fff;box-shadow:0 10px 24px rgba(37,99,235,.24);
    }
    .btn-sr:hover{box-shadow:0 14px 28px rgba(37,99,235,.36);transform:translateY(-1px)}
    .grid-2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
    .grid-3{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}
    .btn-ghost{background:var(--surface-2);color:#1e293b;border-color:var(--border);font-size:13.5px;font-weight:600}
    .btn-ghost:hover{border-color:rgba(37,99,235,.28);background:#fff;transform:translateY(-1px)}
    .url-box{
      margin-top:16px;background:#f8fafc;border:1px solid var(--border);
      border-radius:14px;padding:12px 14px;
    }
    .url-label{display:flex;align-items:center;justify-content:space-between;font-size:11.5px;font-weight:700;color:var(--muted);text-transform:uppercase;letter-spacing:.05em;margin-bottom:6px}
    .url-code{display:block;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:#2563eb;word-break:break-all}
    .section-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:14px;flex-wrap:wrap}
    .section-title{margin:0;font-size:17px;font-weight:800;color:#0f172a;display:flex;align-items:center;gap:8px}
    .section-sub{margin:0;font-size:12.5px;color:var(--muted)}
    .feat-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
    .feat{
      padding:16px;border-radius:18px;background:#f8fafc;border:1px solid rgba(15,23,42,.07);
      transition:transform .2s ease,border-color .2s ease,background .2s ease,box-shadow .2s ease;
      display:flex;flex-direction:column;justify-content:space-between;gap:8px;
    }
    .feat[role="button"]{cursor:pointer}
    .feat:hover{transform:translateY(-3px);border-color:var(--border-gold);background:#fff;box-shadow:0 12px 28px rgba(15,23,42,.08)}
    .feat-more{font-size:11.5px;font-weight:700;color:var(--gold);display:inline-flex;align-items:center;gap:4px;margin-top:4px}
    .modal-backdrop{
      position:fixed;inset:0;z-index:50;display:none;align-items:center;justify-content:center;padding:16px;
      background:rgba(15,23,42,.45);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);
    }
    .modal-backdrop.open{display:flex}
    .modal{
      width:100%;max-width:760px;max-height:86dvh;overflow:auto;
      background:#ffffff;border:1px solid var(--border-gold);border-radius:24px;padding:22px;
      box-shadow:0 24px 64px rgba(15,23,42,.22);
    }
    .modal-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px}
    .modal-head h3{margin:0;font-size:17px;color:#0f172a}
    .modal-close{
      width:34px;height:34px;border-radius:10px;border:1px solid var(--border);
      background:#f1f5f9;color:#0f172a;font-size:18px;cursor:pointer;display:grid;place-items:center;
    }
    .preview-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(145px,1fr));gap:10px}
    .preview-item{
      background:#f8fafc;border:1px solid var(--border);border-radius:14px;padding:8px;text-align:center;
    }
    .preview-item img{width:100%;height:145px;object-fit:contain;border-radius:10px;background:#fff;display:block}
    .preview-item span{display:block;margin-top:6px;font-size:11.5px;font-weight:600;color:#334155}
    .feat-icon{
      width:38px;height:38px;border-radius:12px;display:grid;place-items:center;font-size:19px;margin-bottom:10px;
      background:rgba(245,158,11,.14);border:1px solid rgba(245,158,11,.28);
    }
    .feat h3{margin:0 0 4px;font-size:14.5px;font-weight:700;color:#0f172a}
    .feat p{margin:0;font-size:12.8px;color:var(--muted);line-height:1.5}
    .fp-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
    .fp-search{flex:1;min-width:190px;padding:10px 12px;border-radius:12px;border:1px solid var(--border);background:#fff;color:#0f172a;font-size:13.5px}
    .fp-tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
    .fp-tab{padding:6px 12px;border-radius:999px;border:1px solid var(--border);background:#f8fafc;color:#334155;font-size:12px;font-weight:700;cursor:pointer;transition:.15s}
    .fp-tab.active{background:#fef3c7;border-color:#f59e0b;color:#b45309}
    .fp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(122px,1fr));gap:10px;max-height:46vh;overflow-y:auto;padding:2px 4px 6px}
    .fp-item{position:relative;display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:14px;background:#fff;border:2px solid #e2e8f0;cursor:pointer;text-align:center;color:#0f172a;transition:.18s}
    .fp-item:hover{transform:translateY(-2px);box-shadow:0 8px 18px rgba(15,23,42,.08)}
    .fp-item.sel{border-color:#059669;background:#ecfdf5}
    .fp-item img{width:100%;aspect-ratio:1/1;object-fit:contain;border-radius:8px;background:#f8fafc}
    .fp-item .nm{font-size:11.5px;font-weight:700;line-height:1.25;word-break:break-word}
    .fp-item .chk{position:absolute;top:7px;right:7px;width:20px;height:20px;border-radius:6px;background:#f1f5f9;border:1px solid #cbd5e1;display:grid;place-items:center;font-size:12px;font-weight:800;color:#0f172a}
    .fp-item.sel .chk{background:#059669;border-color:#059669;color:#fff}
    .fp-install{margin-top:14px;padding:14px;border-radius:16px;background:#f8fafc;border:1px solid var(--border);display:grid;gap:10px}
    .fp-row{display:grid;grid-template-columns:1fr auto;gap:8px}
    .btn-green{background:linear-gradient(135deg,#10b981,#047857);color:#fff;box-shadow:0 10px 22px rgba(16,185,129,.22)}
    .btn-green:hover{box-shadow:0 14px 28px rgba(16,185,129,.32);transform:translateY(-1px)}
    .pricing-card{
      position:relative;border-radius:22px;padding:22px;
      background:linear-gradient(155deg,rgba(245,158,11,.14),rgba(15,23,42,.88) 48%,rgba(59,130,246,.12));
      border:1px solid var(--border-gold);
    }
    .price-head{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:14px}
    .price-tag{font-size:28px;font-weight:800;color:var(--gold);line-height:1}
    .price-tag span{font-size:13px;font-weight:600;color:#cbd5e1}
    .perk-list{list-style:none;padding:0;margin:0;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px 14px}
    .perk-list li{font-size:13px;color:#e2e8f0;display:flex;align-items:center;gap:8px}
    .perk-list li::before{content:"✓";color:var(--green);font-weight:800}
    .steps{display:grid;gap:10px;margin-top:4px}
    .step{
      display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border-radius:16px;
      background:#f8fafc;border:1px solid rgba(15,23,42,.07);
      transition:border-color .2s ease;
    }
    .step:hover{border-color:rgba(245,158,11,.35);background:#fff}
    .num{
      width:28px;height:28px;border-radius:9px;flex-shrink:0;
      display:grid;place-items:center;font-size:12px;font-weight:800;
      background:rgba(245,158,11,.16);color:#b45309;border:1px solid var(--border-gold);
    }
    .step-txt{font-size:13.5px;color:#334155}
    .step-txt b{color:#0f172a}
    .foot{text-align:center;font-size:12px;color:#64748b;margin-top:6px}
    @media (max-width:600px){
      .feat-grid,.perk-list,.grid-2,.grid-3{grid-template-columns:1fr}
      .card{padding:20px}
    }
    /* Hiệu ứng hover lấy cảm hứng từ Hover.css (Ian Lunn, MIT) */
    .nav-links a{position:relative;overflow:hidden}
    .nav-links a::before{
      content:"";position:absolute;left:51%;right:51%;bottom:2px;height:2px;border-radius:2px;
      background:var(--gold);transition:left .3s ease-out,right .3s ease-out;
    }
    .nav-links a:hover::before{left:10px;right:10px}
    .nav-avatar{transition:transform .5s cubic-bezier(.34,1.56,.64,1)}
    .nav-brand:hover .nav-avatar{transform:rotate(360deg) scale(1.08)}
    .avatar-ring:hover{animation:gradShift 5s ease infinite,hvrPulseGrow .5s ease-in-out infinite alternate}
    @keyframes hvrPulseGrow{to{transform:scale(1.07)}}
    .btn-sr{isolation:isolate}
    .btn-sr::before{
      content:"";position:absolute;inset:0;z-index:-1;border-radius:inherit;
      background:linear-gradient(135deg,#60a5fa,#2563eb);
      transform:scaleX(0);transform-origin:0 50%;transition:transform .35s ease-out;
    }
    .btn-sr:hover::before{transform:scaleX(1)}
    .btn-primary:hover svg,.btn-sr:hover svg{animation:hvrBuzzOut .75s linear 1}
    @keyframes hvrBuzzOut{
      10%{transform:translateX(3px) rotate(2deg)}20%{transform:translateX(-3px) rotate(-2deg)}
      30%{transform:translateX(3px) rotate(2deg)}40%{transform:translateX(-3px) rotate(-2deg)}
      50%{transform:translateX(2px) rotate(1deg)}60%{transform:translateX(-2px) rotate(-1deg)}
      70%{transform:translateX(2px) rotate(1deg)}80%{transform:translateX(-2px) rotate(-1deg)}
      90%{transform:translateX(1px) rotate(0)}100%{transform:translateX(-1px) rotate(0)}
    }
    .btn-ghost:hover{animation:hvrWobbleH 1s ease-in-out 1}
    @keyframes hvrWobbleH{
      16.65%{transform:translateX(6px)}33.3%{transform:translateX(-5px)}49.95%{transform:translateX(4px)}
      66.6%{transform:translateX(-2px)}83.25%{transform:translateX(1px)}100%{transform:translateX(0)}
    }
    .btn-ghost svg{transition:transform .5s ease}
    .btn-ghost:hover svg{transform:rotate(360deg)}
    .feat{position:relative;overflow:hidden}
    .feat::after{
      content:"";position:absolute;left:50%;right:50%;bottom:0;height:3px;
      background:linear-gradient(90deg,var(--gold),var(--pink),var(--blue));
      transition:left .35s ease-out,right .35s ease-out;
    }
    .feat:hover::after{left:0;right:0}
    .feat-icon{transition:transform .3s ease}
    .feat:hover .feat-icon{animation:hvrBobFloat 1.5s ease-in-out infinite}
    @keyframes hvrBobFloat{0%,100%{transform:translateY(-4px)}50%{transform:translateY(-10px) rotate(-6deg)}}
    .feat-more::after{content:"→";display:inline-block;transition:transform .3s ease}
    .feat:hover .feat-more::after{transform:translateX(5px)}
    .step:hover{transform:translateX(4px);transition:transform .25s ease,border-color .2s ease}
    .step:hover .num{animation:hvrPop .3s linear 1;background:var(--gold);color:#0b0f19}
    @keyframes hvrPop{50%{transform:scale(1.25)}}
    .perk-list li{transition:transform .25s ease}
    .perk-list li:hover{transform:translateX(5px)}
    .preview-item{transition:transform .3s ease,box-shadow .3s ease,border-color .3s ease}
    .preview-item:hover{transform:scale(1.04) rotate(-1.5deg);box-shadow:0 12px 26px rgba(0,0,0,.45);border-color:var(--border-gold)}
    .modal-close{transition:transform .3s ease,background .2s}
    .modal-close:hover{transform:rotate(90deg);background:rgba(239,68,68,.22)}
    .pricing-card{transition:transform .35s ease,box-shadow .35s ease}
    .pricing-card:hover{transform:translateY(-4px);box-shadow:0 18px 40px rgba(245,158,11,.18)}
    @media (prefers-reduced-motion:reduce){
      .orb,.dot.ok,.avatar-ring,.btn-primary::after{animation:none}
      .card,.btn,.feat{transition:none;opacity:1;transform:none}
      *,*::before,*::after{animation:none !important;transition:none !important}
    }
  </style>
</head>
<body>
  <div class="bg-orbs" aria-hidden="true">
    <div class="orb orb-1"></div>
    <div class="orb orb-2"></div>
    <div class="orb orb-3"></div>
  </div>

  <!-- 1. THANH ĐIỀU HƯỚNG TRÊN CÙNG -->
  <nav class="nav">
    <a class="nav-brand" href="#top">
      <img class="nav-avatar" src="${avatarUrl}" alt="Khon Avatar">
      <span>KHON</span>
    </a>
    <div class="nav-links">
      <a href="#features">Tính năng</a>
      <a href="#guide">Hướng dẫn</a>
      <a href="#frames-picker">🖼️ Chọn Khung</a>
      <a href="/idol">📸 Idol Selfie</a>
      <a href="/usage">📊 Lượt dùng</a>
    </div>
  </nav>

  <main class="wrap" id="top">
    <!-- 2. HERO: AVATAR, TRẠNG THÁI BACKEND & CÁC NÚT CÀI ĐẶT -->
    <section class="card is-visible">
      <div class="hero-top">
        <span class="brand-pill">
          <svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M5 16L3 5l5.5 5L12 4l3.5 6L21 5l-2 11H5zm14 3c0 .6-.4 1-1 1H6c-.6 0-1-.4-1-1v-1h14v1z"/></svg>
          KHON Gateway
        </span>
        <span class="status-pill" id="gwStatus">
          <span class="dot" id="gwDot"></span>
          <span id="gwText">Đang kiểm tra máy chủ...</span>
        </span>
      </div>

      <div class="hero-profile">
        <div class="avatar-ring">
          <img src="${avatarUrl}" alt="Khon">
          <span class="verified-badge" title="Verified by Khon">✓</span>
        </div>
        <div>
          <h1>Khon Camera &amp; AI</h1>
          <p class="sub">Mở khóa Lốc két gôn, Photobooth 1–4 ảnh, AI Filter, Bói Toán GenZ, <b>55+ App VIP</b> &amp; DNS chống thu hồi 24/7 trong một module duy nhất.</p>
        </div>
      </div>

      <div class="actions" id="install">
        <a class="btn btn-primary" href="/Khon_AntiRevoke.mobileconfig">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>
          1. Tải DNS Chống Thu Hồi (.mobileconfig)
        </a>

        <a class="btn btn-sr" href="${srInstall}">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M4.5 16.5c-1.5 1.26-2 5-2 5s3.74-.5 5-2c.71-.84.7-2.13-.09-2.91a2.18 2.18 0 0 0-2.91-.09z"/><path d="m12 15-3-3a22 22 0 0 1 2-3.95A12.88 12.88 0 0 1 22 2c0 2.72-.78 7.5-6 11a22.35 22.35 0 0 1-4 2z"/><path d="M9 12H4s.55-3.03 2-4c1.62-1.08 5 0 5 0"/><path d="M12 15v5s3.03-.55 4-2c1.08-1.62 0-5 0-5"/></svg>
          2. Thêm nhanh vào Shadowrocket
        </a>

        <div class="grid-3">
          <a class="btn btn-ghost" href="/khon.module?download=1">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
            Tải khon.module
          </a>
          <button class="btn btn-ghost" id="copyBtn" type="button" onclick="copyMod()">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
            <span id="copyTxt">Sao chép link</span>
          </button>
          <a class="btn btn-ghost" href="/usage">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>
            Xem lượt dùng
          </a>
        </div>
      </div>

      <div class="url-box">
        <div class="url-label">
          <span>URL Module Chính Thức</span>
          <span>Raw GitHub</span>
        </div>
        <code class="url-code">${rawModule}</code>
      </div>
    </section>

    <!-- 3. GIỚI THIỆU 6 TÍNH NĂNG & MỞ MODAL XEM MẪU PNG -->
    <section class="card" id="features">
      <div class="section-head">
        <h2 class="section-title">✨ Tính năng nổi bật</h2>
        <p class="section-sub">Bấm vào thẻ để xem mẫu PNG / Filter</p>
      </div>
      <div class="feat-grid">
        <div class="feat" role="button" tabindex="0" onclick="openPreview('gold')">
          <div>
            <div class="feat-icon">👑</div>
            <h3>Lốc két gôn, Video 60s &amp; Digicam</h3>
            <p>Mở khóa Lốc két gôn, ẩn quảng cáo, quay video 60 giây, bộ lọc máy ảnh Digicam / VHS / Noir / Disposable và giữ chuỗi.</p>
          </div>
          <span class="feat-more">Xem mẫu khung PNG</span>
        </div>
        <div class="feat" role="button" tabindex="0" onclick="openPreview('pb')">
          <div>
            <div class="feat-icon">📸</div>
            <h3>Photobooth 1–4 Ảnh</h3>
            <p>Hơn 290+ khung ảnh 1, 2, 3, 4 slot ghép tự động từng tấm ngay khi chụp, hỗ trợ chọn lại slot mượt mà.</p>
          </div>
          <span class="feat-more">Xem mẫu khung PNG</span>
        </div>
        <div class="feat" role="button" tabindex="0" onclick="openPreview('ai')">
          <div>
            <div class="feat-icon">🪄</div>
            <h3>AI Filter &amp; Giải Bài</h3>
            <p>Biến hóa ảnh bằng AI (anime, bóng đá, aesthetic...) — chỉ tính lượt khi tạo ảnh thành công.</p>
          </div>
          <span class="feat-more">Xem mẫu Filter AI</span>
        </div>
        <div class="feat" role="button" tabindex="0" onclick="openPreview('boi')">
          <div>
            <div class="feat-icon">🔮</div>
            <h3>Bói Toán GenZ &amp; Tarot</h3>
            <p>Rút quẻ tình duyên, tài lộc, crush lốp trưởng, nên &amp; kị phong cách GenZ hiển thị sắc nét trên ảnh.</p>
          </div>
          <span class="feat-more">Xem mẫu Bói Toán PNG</span>
        </div>
        <div class="feat">
          <div>
            <div class="feat-icon">💬</div>
            <h3>Custom Captions &amp; Quote</h3>
            <p>Hàng trăm caption pastel, tích xanh chính chủ, Live Now và kho trích dẫn tự động.</p>
          </div>
        </div>
        <div class="feat" role="button" tabindex="0" onclick="openPreview('media')">
          <div>
            <div class="feat-icon">🚀</div>
            <h3>55+ App VIP, Media &amp; DoH</h3>
            <p>YouTube, Spotify, SoundCloud, VSCO, Wink, Meitu, Lightroom, PicsArt, Duolingo, ELSA, CamScanner, WPS &amp; DNS DoH 24/7.</p>
          </div>
          <span class="feat-more">Xem danh sách 55+ App VIP</span>
        </div>
      </div>
    </section>

    <!-- 3B. CHỌN KHUNG GIAO DIỆN WIDGET & CÀI MODULE NGAY TRÊN TRANG CHỦ -->
    <section class="card" id="frames-picker">
      <div class="section-head">
        <h2 class="section-title">🖼️ Chọn Khung Giao Diện Widget</h2>
        <p class="section-sub">Chọn 1 khung hiển thị cho Widget màn hình chính</p>
      </div>
      <div class="fp-bar">
        <input class="fp-search" id="fpSearch" type="search" placeholder="Tìm tên khung Widget (vd: shin, conan, chiikawa, luffy...)">
        <button class="btn btn-ghost" style="width:auto;min-height:40px;padding:8px 12px" type="button" onclick="fpClearAll()">🔄 Mặc định</button>
      </div>
      <div id="fpSelectedBadge" style="font-size:13px;font-weight:700;color:#059669;margin-bottom:10px">Đang chọn: Mặc định (Shin-chan)</div>
      <div class="fp-grid" id="fpGrid"><div style="color:var(--muted);font-size:13px">Đang tải danh sách khung...</div></div>
      <div class="fp-install">
        <div class="section-sub" style="line-height:1.5">
          Giữ <code>khon.module</code> (Full) đang bật nếu muốn dùng AI/Photobooth. Cài bản <b>Dùng kèm Full</b>, đưa lên đầu danh sách Module trong Shadowrocket. Bản <b>Dùng độc lập</b> dành cho máy không dùng Full. Nếu Widget còn giữ ảnh cũ, thử gửi ảnh mới rồi gỡ và thêm lại Widget.
        </div>
        <div class="fp-row">
          <a class="btn btn-green" id="fpAddonInstall" href="#">Dùng kèm Full (giữ AI/Photobooth)</a>
          <button class="btn btn-ghost" style="width:auto;padding:0 14px" type="button" onclick="fpCopy('addon')">Copy link dùng kèm Full</button>
        </div>
        <div class="fp-row">
          <a class="btn btn-primary" id="fpLiteInstall" href="#">Dùng độc lập (không Full)</a>
          <button class="btn btn-ghost" style="width:auto;padding:0 14px" type="button" onclick="fpCopy('lite')">Copy link tách riêng</button>
        </div>
        <div id="fpToast" style="font-size:12.5px;font-weight:600;color:#059669;min-height:18px"></div>
      </div>
    </section>

    <!-- 4. HƯỚNG DẪN CÀI ĐẶT 4 BƯỚC TRÊN IPHONE -->
    <section class="card" id="guide">
      <div class="section-head">
        <h2 class="section-title">📱 Hướng dẫn cài đặt nhanh (Safari)</h2>
        <p class="section-sub">4 bước xong trong 1 phút</p>
      </div>
      <div class="steps">
        <div class="step">
          <span class="num">01</span>
          <div class="step-txt">Bấm <b>1. Tải DNS Chống Thu Hồi</b> → chọn <b>Cho phép</b>, sau đó vào <b>Cài đặt → Đã tải về hồ sơ → Cài đặt</b>.</div>
        </div>
        <div class="step">
          <span class="num">02</span>
          <div class="step-txt">Bấm <b>2. Thêm nhanh vào Shadowrocket</b> (hoặc sao chép URL module dán vào mục <b>Modules</b>).</div>
        </div>
        <div class="step">
          <span class="num">03</span>
          <div class="step-txt">Trong Shadowrocket, bật <b>Giải mã HTTPS (HTTPS Decryption)</b> và tin cậy chứng chỉ tại <b>Cài đặt chung → Giới thiệu → Cài đặt tin cậy chứng chỉ</b>.</div>
        </div>
        <div class="step">
          <span class="num">04</span>
          <div class="step-txt">Bật VPN Shadowrocket rồi mở Locket. Khi cần cập nhật cấu hình mới: tạm tắt DNS về <b>Tự động</b>, Update Module, mở Locket rồi bật lại DNS.</div>
        </div>
      </div>
    </section>

    <p class="foot">KHON Edge Gateway • Powered by Cloudflare Workers • <a href="/usage" style="color:var(--muted);text-decoration:none">📊 Thống kê lượt dùng</a></p>
  </main>

  <!-- 6. MODAL XEM TRƯỚC MẪU PNG / FILTER -->
  <div class="modal-backdrop" id="previewModal" onclick="if(event.target===this)closePreview()">
    <div class="modal" role="dialog" aria-modal="true" aria-labelledby="modalTitle">
      <div class="modal-head">
        <h3 id="modalTitle">Xem trước</h3>
        <button class="modal-close" type="button" onclick="closePreview()" aria-label="Đóng">×</button>
      </div>
      <div id="modalBody"></div>
    </div>
  </div>

  <script>
    const IMG_BASE = "${GITHUB_RAW_BASE}/images/";
    const PREVIEWS = {
      gold: {
        title: "👑 Trend Hot & Comment PNG (16 mẫu)",
        items: [
          { src: IMG_BASE + "trend_bang_tin_khan.png", label: "Bảng Tin Khẩn" },
          { src: IMG_BASE + "trend_camera_an_ninh.png", label: "Camera An Ninh" },
          { src: IMG_BASE + "trend_binh_luan_duoc_ghim.png", label: "Bình Luận Được Ghim" },
          { src: IMG_BASE + "trend_chat_nhom_leak.png", label: "Chat Nhóm Leak" },
          { src: IMG_BASE + "cmt_siuu.png", label: "Ronaldo SIUUU" },
          { src: IMG_BASE + "cmt_sontung.png", label: "Sơn Tùng" },
          { src: IMG_BASE + "cmt_locket.png", label: "Comment Locket" },
          { src: IMG_BASE + "cmt_binh_luan_minh_tue.png", label: "Minh Tuệ" },
          { src: IMG_BASE + "cmt_chi_can_mot_vet_xuoc.png", label: "Chỉ Cần 1 Vết Xước" },
          { src: IMG_BASE + "cmt_lien_quan_love_lop.png", label: "Love & Lốp" },
          { src: IMG_BASE + "cmt_phai_luon_tu_te.png", label: "Phải Luôn Tử Tế" },
          { src: IMG_BASE + "cmt_posst.png", label: "Tấm Cuối Đáng Đăng" },
          { src: IMG_BASE + "cmt_duanma.png", label: "Dự Án Ma" },
          { src: IMG_BASE + "cmt_dichup.png", label: "Đi Chụp" },
          { src: IMG_BASE + "cmt_chuano.png", label: "Chưa Nổ" },
          { src: IMG_BASE + "cmt_flash.png", label: "Flash" }
        ]
      },
      pb: {
        title: "📸 Mẫu Khung Photobooth 1–4 Ảnh (24 mẫu)",
        items: [
          { src: IMG_BASE + "pb_khung1_Camera_iPhone.png", label: "Camera iPhone (1 ảnh)" },
          { src: IMG_BASE + "pb_khung1_camfuji.png", label: "Cam Fuji (1 ảnh)" },
          { src: IMG_BASE + "pb_khung1_anh_hellokitty_v_sao.png", label: "Hello Kitty (1 ảnh)" },
          { src: IMG_BASE + "pb_khung1_card.png", label: "Thẻ Thanh Xuân (1 ảnh)" },
          { src: IMG_BASE + "pb_khung1_film_nostalgia.png", label: "Film Nostalgia (1 ảnh)" },
          { src: IMG_BASE + "pb_khung1_denim_ripped.png", label: "Denim Ripped (1 ảnh)" },
          { src: IMG_BASE + "pb_khung2_cafeday.png", label: "Cafe Day (2 ảnh)" },
          { src: IMG_BASE + "pb_khung2_camera_pic.png", label: "Camera Pic (2 ảnh)" },
          { src: IMG_BASE + "pb_khung2_cinnamoroll.png", label: "Cinnamoroll (2 ảnh)" },
          { src: IMG_BASE + "pb_khung2_cuoi_vespa.png", label: "Cưỡi Vespa (2 ảnh)" },
          { src: IMG_BASE + "pb_khung2_di_choi_thoi.png", label: "Đi Chơi Thôi (2 ảnh)" },
          { src: IMG_BASE + "pb_khung2_anhdep.png", label: "Ảnh Đẹp (2 ảnh)" },
          { src: IMG_BASE + "pb_khung3_daily_us.png", label: "Daily Us (3 ảnh)" },
          { src: IMG_BASE + "pb_khung3_da_bao.png", label: "Đã Bảo (3 ảnh)" },
          { src: IMG_BASE + "pb_khung3_fruit.png", label: "Fruit (3 ảnh)" },
          { src: IMG_BASE + "pb_khung3_christmas1.png", label: "Christmas (3 ảnh)" },
          { src: IMG_BASE + "pb_khung4_4cut.png", label: "4Cut Classic (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_besties.png", label: "Besties (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_bloom_diary.png", label: "Bloom Diary (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_berry_days.png", label: "Berry Days (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_bt21_do.png", label: "BT21 Đỏ (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_bt21_tim.png", label: "BT21 Tím (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_bts.png", label: "BTS (4 ảnh)" },
          { src: IMG_BASE + "pb_khung4_capybara_ca_phe.png", label: "Capybara Cà Phê (4 ảnh)" }
        ]
      },
      ai: {
        title: "🪄 Mẫu AI Filter & Giải Bài (20 mẫu)",
        items: [
          { src: IMG_BASE + "ai_cr7_portugal.png", label: "CR7 Portugal" },
          { src: IMG_BASE + "ai_messi_argentina.png", label: "Messi Argentina" },
          { src: IMG_BASE + "ai_neymar_brazil.png", label: "Neymar Brazil" },
          { src: IMG_BASE + "ai_jollibee.png", label: "Jollibee" },
          { src: IMG_BASE + "ai_gojo_satoru.png", label: "Gojo Satoru" },
          { src: IMG_BASE + "ai_giai_bai.png", label: "AI Giải Bài" },
          { src: IMG_BASE + "ai_shopee_food.png", label: "ShopeeFood" },
          { src: IMG_BASE + "ai_nak_ve_than.png", label: "Nakroth Vệ Thần" },
          { src: IMG_BASE + "ai_harry_potter.png", label: "Harry Potter" },
          { src: IMG_BASE + "ai_minecraft.png", label: "Minecraft" },
          { src: IMG_BASE + "ai_golden_hour.png", label: "Golden Hour" },
          { src: IMG_BASE + "ai_watercolor_art.png", label: "Watercolor Art" },
          { src: IMG_BASE + "ai_fireworks.png", label: "Fireworks" },
          { src: IMG_BASE + "ai_fire_flame.png", label: "Fire Flame" },
          { src: IMG_BASE + "ai_ocean_underwater.png", label: "Ocean Underwater" },
          { src: IMG_BASE + "ai_pirate_hat.png", label: "Pirate Hat" },
          { src: IMG_BASE + "ai_rain_storm.png", label: "Rain Storm" },
          { src: IMG_BASE + "ai_ufo_alien.png", label: "UFO Alien" },
          { src: IMG_BASE + "ai_cute_zombie.png", label: "Cute Zombie" },
          { src: IMG_BASE + "ai_fortnite_llama.png", label: "Fortnite Llama" }
        ]
      },
      boi: {
        title: "🔮 Mẫu Bói Toán GenZ & Tarot (10 mẫu)",
        items: [
          { src: IMG_BASE + "fx_boi_toan.png", label: "Bói Toán Hôm Nay" },
          { src: IMG_BASE + "fx_boi_tinh_duyen.png", label: "Bói Tình Duyên" },
          { src: IMG_BASE + "fx_boi_tarot.png", label: "Bói Bài Tarot" },
          { src: IMG_BASE + "fx_boi_crush.png", label: "Bói Crush Lốp Trưởng" },
          { src: IMG_BASE + "fx_boi_tai_loc.png", label: "Bói Tài Lộc" },
          { src: IMG_BASE + "fx_boi_hoc_hanh.png", label: "Bói Học Hành" },
          { src: IMG_BASE + "fx_boi_cung.png", label: "Bói Cung Hoàng Đạo" },
          { src: IMG_BASE + "fx_boi_an_gi.png", label: "Hôm Nay Ăn Gì" },
          { src: IMG_BASE + "fx_boi_kiep_truoc.png", label: "Kiếp Trước Là Ai" },
          { src: IMG_BASE + "fx_boi_nen_ky.png", label: "Nên Hay Kị" }
        ]
      },
      media: {
        title: "🚀 Danh sách 55+ App VIP, Media & DoH tích hợp sẵn",
        html: '<div style="display:grid;gap:10px;font-size:13px;color:#cbd5e1">' +
          '<div class="step"><span class="num">🎵</span><div class="step-txt"><b>Nhạc, Phim &amp; Giải trí:</b> YouTube Premium (chặn QC, nền, PiP), Spotify Premium, SoundCloud Go+, Bilibili, Emby Premiere, Rophim VIP, Webfilm, Boom 3D, Musixmatch, djay Pro AI.</div></div>' +
          '<div class="step"><span class="num">📸</span><div class="step-txt"><b>Ảnh, Camera &amp; Video:</b> VSCO, Meitu, Wink, SNOW / EPIK, BeautyPlus, B612 Kaji, PicsArt Gold, Photoshop Express, Lightroom, Darkroom Pro, OldRoll, Fimo, Varlens, Polarr, Alight Motion, KineMaster, Funimate, InVideo, Splice, Remini, Focos.</div></div>' +
          '<div class="step"><span class="num">🎓</span><div class="step-txt"><b>Học tập &amp; Ngoại ngữ:</b> Duolingo Super/Max, ELSA Speak VIP, Busuu, Cake, Quizlet, Photomath Plus, Grammarly, Lingvist, Mondly, Memrise, iTranslate Pro.</div></div>' +
          '<div class="step"><span class="num">📄</span><div class="step-txt"><b>Công việc, Ghi chú &amp; PDF:</b> CamScanner, WPS Office Super VIP, PDF Expert, Documents, Adobe Scan, iLovePDF, Smallpdf, Notability Plus, Craft Docs, Day One, Sorted³, Agenda, Fantastical, XMind Pro, Flomo, Drafts.</div></div>' +
          '<div class="step"><span class="num">🛡️</span><div class="step-txt"><b>Sức khỏe, Tiện ích &amp; DoH:</b> Calm, Headspace, Daily Yoga, Keep, MyFitnessPal, Endel, Alarmy, Peak, Truecaller Gold, AdGuard Safari, Aloha Browser, AccuWeather, Nicegram &amp; DNS chống thu hồi 24/7 (<code>/dns-query</code>).</div></div>' +
        '</div>'
      }
    };
    function openPreview(key){
      const cfg = PREVIEWS[key];
      if(!cfg) return;
      document.getElementById("modalTitle").textContent = cfg.title;
      const body = document.getElementById("modalBody");
      if(cfg.html){
        body.innerHTML = cfg.html;
      } else {
        body.innerHTML = '<div class="preview-grid">' + cfg.items.map((it) =>
          '<div class="preview-item"><img src="' + it.src + '" alt="' + it.label + '" loading="lazy"><span>' + it.label + '</span></div>'
        ).join("") + '</div>';
      }
      document.getElementById("previewModal").classList.add("open");
    }
    function closePreview(){
      document.getElementById("previewModal").classList.remove("open");
    }
    document.addEventListener("keydown", (e) => { if(e.key === "Escape") closePreview(); });
    function copyMod(){
      const btn = document.getElementById("copyTxt");
      navigator.clipboard.writeText("${rawModule}").then(() => {
        btn.textContent = "Đã sao chép!";
        setTimeout(() => { btn.textContent = "Sao chép link"; }, 2000);
      });
    }
    if ("IntersectionObserver" in window) {
      const io = new IntersectionObserver((entries) => {
        entries.forEach((e) => {
          if (e.isIntersecting) {
            e.target.classList.add("is-visible");
            io.unobserve(e.target);
          }
        });
      }, { threshold: 0.08 });
      document.querySelectorAll(".card:not(.is-visible)").forEach((el) => io.observe(el));
    } else {
      document.querySelectorAll(".card").forEach((el) => el.classList.add("is-visible"));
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

    // Inline Widget Frame Selector logic (Single-Select)
    let FP_ITEMS = [];
    let fpSelectedId = "";
    let fpSelectedUrl = "";
    let fpSelectedName = "";

    function fpGetUrls() {
      const origin = location.origin;
      const q = fpSelectedUrl ? "?frame=" + encodeURIComponent(fpSelectedUrl) : "";
      return { addon: origin + "/khon-addon.module" + q, lite: origin + "/khon-lite.module" + q };
    }
    function fpUpdateLinks() {
      const badge = document.getElementById("fpSelectedBadge");
      if (badge) badge.textContent = fpSelectedName ? ("Đang chọn: " + fpSelectedName) : "Đang chọn: Mặc định (Shin-chan)";
      const u = fpGetUrls();
      const a1 = document.getElementById("fpAddonInstall");
      const a2 = document.getElementById("fpLiteInstall");
      if (a1) a1.href = "shadowrocket://install?module=" + encodeURIComponent(u.addon);
      if (a2) a2.href = "shadowrocket://install?module=" + encodeURIComponent(u.lite);
    }
    function fpCopy(kind) {
      const u = fpGetUrls()[kind];
      navigator.clipboard?.writeText(u).then(() => {
        document.getElementById("fpToast").textContent = "Đã sao chép: " + u;
      }).catch(() => prompt("Sao chép link module:", u));
    }
    function fpFiltered() {
      const term = (document.getElementById("fpSearch")?.value || "").trim().toLowerCase();
      return FP_ITEMS.filter((it) => {
        if (term && !it.name.toLowerCase().includes(term) && !it.id.toLowerCase().includes(term)) return false;
        return true;
      });
    }
    function fpRenderGrid() {
      const grid = document.getElementById("fpGrid");
      if (!grid) return;
      const list = fpFiltered();
      grid.innerHTML = "";
      if (!list.length) {
        grid.innerHTML = '<div style="color:var(--muted);font-size:13px">Không có khung phù hợp.</div>';
        return;
      }
      list.forEach((it) => {
        const el = document.createElement("button");
        el.type = "button";
        const isSel = fpSelectedId === it.id;
        el.className = "fp-item" + (isSel ? " sel" : "");
        el.innerHTML = '<span class="chk">' + (isSel ? "✓" : "") + '</span><img loading="lazy" alt=""><div class="nm"></div>';
        el.querySelector("img").src = it.imageUrl;
        el.querySelector(".nm").textContent = it.name;
        el.onclick = () => {
          if (fpSelectedId === it.id) {
            fpSelectedId = "";
            fpSelectedUrl = "";
            fpSelectedName = "";
          } else {
            fpSelectedId = it.id;
            fpSelectedUrl = it.imageUrl;
            fpSelectedName = it.name;
          }
          fpUpdateLinks();
          fpRenderGrid();
        };
        grid.appendChild(el);
      });
    }
    function fpClearAll() {
      fpSelectedId = "";
      fpSelectedUrl = "";
      fpSelectedName = "";
      fpUpdateLinks();
      fpRenderGrid();
    }
    document.getElementById("fpSearch")?.addEventListener("input", fpRenderGrid);
    fpUpdateLinks();
    fetch("/frames/catalog").then((r) => r.json()).then((d) => {
      const all = Array.isArray(d && d.items) ? d.items : [];
      FP_ITEMS = all.filter((it) => it.groupId === "group_frames");
      if (!FP_ITEMS.length) FP_ITEMS = all;
      fpRenderGrid();
    }).catch(() => {});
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
  // Danh nhân, doanh nhân & nhân vật hiện đại (Việt Nam & Quốc tế)
  { quote: "Muốn lương 10.000 USD, hãy tắt điện thoại đi và bớt hóng các bình luận trên mạng xã hội.", author: "Hoàng Nam Tiến" },
  { quote: "Muốn ngồi ở vị trí không ai ngồi được thì phải chịu được cảm giác không ai chịu được.", author: "Sơn Tùng M-TP" },
  { quote: "Khác biệt hay là chết.", author: "Đặng Lê Nguyên Vũ" },
  { quote: "Làm gì cũng phải làm đến nơi đến chốn, đã không làm thì thôi, đã làm phải đứng đầu.", author: "Phạm Nhật Vượng" },
  { quote: "Đừng làm việc chăm chỉ, hãy làm việc thông minh.", author: "Shark Thái Vân Linh" },
  { quote: "Áp lực tạo nên kim cương.", author: "Nguyễn Thúc Thùy Tiên" },
  { quote: "Stay hungry, stay foolish.", author: "Steve Jobs" },
  { quote: "Hãy sống như thể hôm nay là ngày cuối cùng bạn được sống.", author: "Steve Jobs" },
  { quote: "Đừng cố gắng trở thành bản sao của bất kỳ ai, hãy là phiên bản tốt nhất của chính mình.", author: "Hà Anh Tuấn" },
  { quote: "Bình yên nhất là khi không còn muốn hơn thua với cuộc đời.", author: "Hồ Ngọc Hà" },
  { quote: "Cứ đi rồi sẽ đến, cứ gõ cửa rồi cửa sẽ mở.", author: "Khánh Vy" },
  { quote: "Mình thích thì mình làm thôi.", author: "Sơn Tùng M-TP" },
  { quote: "Trên đời này cái quái gì cũng có thể xảy ra.", author: "Mai Ngô" },
  { quote: "Hạnh phúc không phải là đích đến, mà là cách chúng ta đi.", author: "Thích Nhất Hạnh" },
  { quote: "Thở vào tâm tĩnh lặng, thở ra miệng mỉm cười.", author: "Thích Nhất Hạnh" },
  { quote: "Kẻ mạnh không phải kẻ giẫm lên vai kẻ khác, mà là kẻ nâng đỡ người khác trên đôi vai mình.", author: "Nam Cao" },
  { quote: "Tuổi trẻ đừng chọn an nhàn, hãy chọn trải nghiệm.", author: "Nguyễn Nhật Ánh" },
  { quote: "Có những ngày thấy mình lớn lên chỉ sau một lần im lặng.", author: "Nguyễn Nhật Ánh" },
  { quote: "Đừng so sánh chương 1 của mình với chương 20 của người khác.", author: "Jon Acuff" },
  { quote: "Tương lai thuộc về những ai tin vào vẻ đẹp của giấc mơ.", author: "Eleanor Roosevelt" },
  { quote: "Bắt đầu từ nơi bạn đang đứng, dùng những gì bạn đang có, làm những gì bạn có thể.", author: "Arthur Ashe" },
  { quote: "Thành công không phải là điểm đến, mà là cả một hành trình.", author: "Arthur Ashe" },
  { quote: "Không có áp lực, không có kim cương.", author: "Thomas Carlyle" },
  { quote: "Đừng đợi cơ hội, hãy tự tạo ra nó.", author: "George Bernard Shaw" },
  { quote: "Đừng để nỗi sợ thua cuộc lớn hơn niềm vui chiến thắng.", author: "Robert Kiyosaki" },
  { quote: "Chính thái độ của bạn mới quyết định độ cao của bạn.", author: "Zig Ziglar" },
  { quote: "Yêu nhau không phải là nhìn nhau, mà là cùng nhau nhìn về một hướng.", author: "Antoine de Saint-Exupéry" },
  { quote: "Người ta chỉ nhìn thấy rõ bằng trái tim; điều cốt yếu thì mắt thường không thấy được.", author: "Antoine de Saint-Exupéry" },
  { quote: "Cách tốt nhất để dự đoán tương lai là tự mình tạo ra nó.", author: "Peter Drucker" },
  { quote: "Trí tưởng tượng quan trọng hơn kiến thức.", author: "Albert Einstein" },
  { quote: "Giữa mùa đông lạnh giá, tôi mới nhận ra trong mình có một mùa hè bất diệt.", author: "Albert Camus" },
  { quote: "Hãy là chính sự thay đổi mà bạn muốn thấy ở thế giới này.", author: "Mahatma Gandhi" },
  { quote: "Làm những việc bình thường với một tình yêu phi thường.", author: "Mẹ Teresa" },
  { quote: "Thành công lớn nhất là đứng dậy sau mỗi lần vấp ngã.", author: "Nelson Mandela" },
  { quote: "Mọi thứ dường như bất khả thi cho đến khi nó được hoàn thành.", author: "Nelson Mandela" },
  { quote: "Đừng đếm những ngày đã qua, hãy làm cho từng ngày đều đáng giá.", author: "Muhammad Ali" },
  { quote: "Tôi ghét từng phút tập luyện, nhưng tôi tự nhủ đừng bỏ cuộc.", author: "Muhammad Ali" },
  { quote: "Không ai có thể làm bạn cảm thấy tự ti nếu không có sự đồng ý của bạn.", author: "Eleanor Roosevelt" },
  { quote: "Hạnh phúc phụ thuộc vào chính chúng ta.", author: "Aristotle" },
  { quote: "Kiên nhẫn là đắng cay, nhưng quả ngọt của nó lại vô cùng.", author: "Aristotle" },
  // Triết học
  { quote: "Biết rằng mình không biết gì, đó mới là trí tuệ thật sự.", author: "Socrates" },
  { quote: "Cuộc sống không được chiêm nghiệm thì không đáng sống.", author: "Socrates" },
  { quote: "Điều duy nhất không thay đổi chính là sự thay đổi.", author: "Heraclitus" },
  { quote: "Tôi tư duy, nên tôi tồn tại.", author: "René Descartes" },
  { quote: "May mắn thực chất là sự chuẩn bị gặp đúng thời cơ.", author: "Seneca" },
  { quote: "Chúng ta thường đau khổ trong trí tưởng tượng nhiều hơn là trong thực tế.", author: "Seneca" },
  { quote: "Thời gian không thiếu, chỉ là chúng ta lãng phí quá nhiều.", author: "Seneca" },
  { quote: "Hạnh phúc của cuộc đời bạn phụ thuộc vào chất lượng những suy nghĩ của bạn.", author: "Marcus Aurelius" },
  { quote: "Bạn có quyền kiểm soát tâm trí mình, chứ không phải những sự kiện bên ngoài.", author: "Marcus Aurelius" },
  { quote: "Chỉ cần bạn không dừng lại, đi chậm một chút cũng chẳng sao.", author: "Khổng Tử" },
  { quote: "Đi một dặm đường mới bắt đầu từ một bước chân.", author: "Lão Tử" },
  { quote: "Biết mình biết ta, trăm trận trăm thắng.", author: "Tôn Tử" },
  { quote: "Người chinh phục được chính mình là chiến binh vĩ đại nhất.", author: "Khổng Tử" },
  { quote: "Khởi đầu tốt đẹp là đã đi được một nửa chặng đường.", author: "Plato" },
  { quote: "Đừng giải thích nhiều, bạn bè không cần và kẻ thù không tin.", author: "Elbert Hubbard" },
  // Thể thao
  { quote: "Giấc mơ không tự thành hiện thực nếu bạn không thức dậy và hành động.", author: "Cristiano Ronaldo" },
  { quote: "Tài năng mà không có chăm chỉ thì chẳng là gì cả.", author: "Cristiano Ronaldo" },
  { quote: "Bạn phải chiến đấu để chạm tới ước mơ, phải hy sinh và làm việc hết mình.", author: "Lionel Messi" },
  { quote: "Có những điều trong cuộc sống quan trọng hơn việc thắng hay thua một trận đấu.", author: "Lionel Messi" },
  { quote: "Đừng kể cho cả thế giới kế hoạch của bạn, hãy cho họ xem kết quả.", author: "Kobe Bryant" },
  { quote: "Nếu bạn sợ thất bại, bạn chắc chắn sẽ thất bại.", author: "Kobe Bryant" },
  { quote: "Tôi không sợ người luyện 10.000 cú đá, tôi chỉ sợ người luyện 1 cú đá 10.000 lần.", author: "Lý Tiểu Long" },
  { quote: "Hãy như nước, bạn của tôi.", author: "Lý Tiểu Long" },
  { quote: "Tài năng giúp thắng một trận đấu, tinh thần đồng đội giúp vô địch cả mùa giải.", author: "Michael Jordan" },
  { quote: "Tôi có thể chấp nhận thất bại, nhưng tôi không thể chấp nhận việc không cố gắng.", author: "Michael Jordan" },
  { quote: "Không có đường tắt nào dẫn đến bất kỳ nơi nào đáng đến.", author: "Beverly Sills" },
  { quote: "Áp lực là đặc quyền của những người dám bước ra sân lớn.", author: "Billie Jean King" },
  { quote: "Thắng không kiêu, bại không nản.", author: "Trần Hưng Đạo" },
  { quote: "Khi đôi chân mỏi mệt, hãy chạy bằng trái tim.", author: "Park Hang-seo" },
  { quote: "Không bao giờ là quá muộn để trở thành phiên bản bạn hằng mơ ước.", author: "George Eliot" },
  // Âm nhạc & Lời bài hát (tình cảm)
  { quote: "Sống trong đời sống cần có một tấm lòng, để làm gì em biết không? Để gió cuốn đi.", author: "Trịnh Công Sơn" },
  { quote: "Bao nhiêu năm rồi còn mãi ra đi, đi đâu loanh quanh cho đời mỏi mệt.", author: "Trịnh Công Sơn" },
  { quote: "Thương nhau thì đừng để lỡ nhau giữa những ngày còn trẻ.", author: "Vũ." },
  { quote: "Em ổn mà, chỉ là trời hôm nay hơi nhiều mây một chút.", author: "Vũ." },
  { quote: "Giá như anh có thể giữ em ở lại lâu hơn một nhịp tim.", author: "Vũ." },
  { quote: "Chỉ cần ngồi bên nhau, im lặng cũng thành một bản nhạc đẹp.", author: "Ngọt" },
  { quote: "Tháng tư là lời nói dối của em, nhưng nỗi nhớ thì là thật.", author: "Hà Anh Tuấn" },
  { quote: "Anh chỉ muốn nói rằng anh thương em hơn cả những gì anh từng viết.", author: "Hà Anh Tuấn" },
  { quote: "Có chàng trai viết lên cây, lời yêu thương cô gái ấy.", author: "Phan Mạnh Quỳnh" },
  { quote: "Gặp được nhau giữa thế gian rộng lớn này, đã là một điều kỳ diệu.", author: "Phan Mạnh Quỳnh" },
  { quote: "Sau tất cả, mình lại trở về với nhau.", author: "ERIK" },
  { quote: "Có hẹn với thanh xuân, có hẹn với người làm tim mình rung động.", author: "MONSTAR" },
  { quote: "Nắng ấm xa dần rồi, nhưng nụ cười của em vẫn ở lại.", author: "Sơn Tùng M-TP" },
  { quote: "Giữa hàng vạn người lướt qua, ánh mắt anh vẫn chỉ tìm mỗi em.", author: "Sơn Tùng M-TP" },
  { quote: "Mình cùng nhau đóng băng khoảnh khắc này lại nhé, để mai sau còn nhớ.", author: "Thùy Chi" },
  { quote: "Chờ một người không khó, khó là lòng vẫn thương dù chẳng còn lý do.", author: "Trung Quân Idol" },
  { quote: "Độc thân không phải là ế, mà là đang chờ người thật lòng để thương.", author: "Bích Phương" },
  { quote: "Bầu trời hôm nay thật đẹp, nhưng đẹp nhất vẫn là khi có em bên cạnh.", author: "MONO" },
  { quote: "Anh chẳng cần gì nhiều, chỉ cần mỗi ngày đều được thấy em bình yên.", author: "Hoàng Dũng" },
  { quote: "Em là nàng thơ của riêng anh, dịu dàng như nắng sớm ban mai.", author: "Hoàng Dũng" },
  // Điện ảnh & Sách
  { quote: "Cuộc đời giống như một hộp sô-cô-la, bạn sẽ chẳng bao giờ biết mình sẽ nhận được viên nào.", author: "Forrest Gump" },
  { quote: "Sau ngày hôm nay, ngày mai sẽ lại là một ngày mới.", author: "Margaret Mitchell — Cuốn Theo Chiều Gió" },
  { quote: "Với sức mạnh càng lớn, trách nhiệm càng cao.", author: "Stan Lee — Spider-Man" },
  { quote: "Chính những lựa chọn của chúng ta mới cho thấy ta thật sự là ai.", author: "J.K. Rowling — Harry Potter" },
  { quote: "Hạnh phúc vẫn có thể tìm thấy ngay cả trong những thời khắc tăm tối nhất.", author: "J.K. Rowling — Harry Potter" },
  { quote: "Dù thế nào đi nữa, đừng bao giờ đánh mất nụ cười của chính mình.", author: "Eiichiro Oda — One Piece" },
  { quote: "Nếu không tự mạo hiểm, bạn chẳng thể tạo ra tương lai.", author: "Eiichiro Oda — One Piece" },
  { quote: "Hãy giữ gương mặt hướng về ánh nắng, bóng tối sẽ lùi lại phía sau.", author: "Walt Whitman" },
  { quote: "Đừng khóc vì mọi chuyện đã kết thúc, hãy cười vì nó đã xảy ra.", author: "Dr. Seuss" },
  { quote: "Hôm nay bạn là bạn, điều đó còn chân thật hơn mọi sự thật.", author: "Dr. Seuss" },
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
  { headline: "TIN KHẨN: ĐỘ OVERTHINKING ĐÃ CHẠM MỐC BÁO ĐỘNG ĐỎ", subtext: "Nghĩ nhiều quá nên phải chụp Locket giải tỏa", category: "BREAKING NEWS" },
  { headline: "LIVE NOW: ĐANG TRONG TRẠNG THÁI HẾT PIN XÃ GIAO", subtext: "Chỉ giao tiếp bằng ảnh và meme", category: "LIVE NOW" },
  { headline: "TIN NÓNG: PHÁT HIỆN NGƯỜI VỪA NGỦ DẬY ĐÃ ĐÒI ĐI NGỦ TIẾP", subtext: "Giấc ngủ là chân ái cuộc đời", category: "TIN NÓNG" },
  { headline: "BẢN TIN CHÍNH THỨC: HÔM NAY TỪ CHỐI MỌI DEADLINE", subtext: "Tâm trạng chỉ hợp đi dạo và uống matcha", category: "BREAKING NEWS" },
  { headline: "CẢNH BÁO: TÍN HIỆU VŨ TRỤ BẢO HÔM NAY PHẢI ĂN NGON", subtext: "Bỏ qua chế độ giảm cân trong 24 giờ tới", category: "LIVE NOW" },
  { headline: "TIN ĐỘC QUYỀN: CRUSH VỪA SEEN TIN NHẮN CÁCH ĐÂY 3 GIỜ", subtext: "Vẫn đang tự an ủi là người ta bận", category: "BREAKING NEWS" },
  { headline: "TRỰC TIẾP: VÍ TIỀN ĐANG HẤP HỐI TRƯỚC NGÀY LƯƠNG VỀ", subtext: "Sống qua ngày bằng niềm tin và mì gói", category: "LIVE NOW" },
  { headline: "TIN VỈA HÈ: ĐỘ LƯỜI HÔM NAY ĐẠT CHỈ SỐ KỶ LỤC", subtext: "Nằm im một chỗ cũng thấy mệt", category: "TIN NÓNG" },
  { headline: "THÔNG BÁO: ĐÃ BẬT CHẾ ĐỘ VÔ TRI TOÀN PHẦN", subtext: "Không suy nghĩ, không lo âu, chỉ cười", category: "LIVE NOW" },
  { headline: "CẬP NHẬT: TÓC HÔM NAY NGOAN BẤT NGỜ KHÔNG CẦN CHỈNH", subtext: "Phải chụp ngay kẻo 5 phút nữa lại xù", category: "BREAKING NEWS" },
  { headline: "TIN NÓNG HỔI: CƠN THÈM TRÀ SỮA ĐÃ VƯỢT QUÁ TẦM KIỂM SOÁT", subtext: "Cần một ly full topping ngay lập tức", category: "TIN NÓNG" },
  { headline: "LIVE NOW: ĐANG GIẢ VỜ CHĂM CHỈ NHƯNG THỰC RA ĐANG LƯỚT LOCKET", subtext: "Ánh mắt tập trung nhưng tâm hồn đi chơi", category: "LIVE NOW" },
  { headline: "BÁO ĐỘNG: MỨC ĐỘ HƯỚNG NỘI ĐÃ TĂNG LÊN 999%", subtext: "Xin phép hủy mọi kèo đột xuất hôm nay", category: "BREAKING NEWS" },
  { headline: "TIN MỚI NHẬN: PHÁT HIỆN MỘT TÂM HỒN ĐẸP ĐANG CẦN ĐƯỢC DỖ", subtext: "Dỗ bằng đồ ăn là hiệu quả nhất", category: "TIN NÓNG" },
  { headline: "TRỰC TIẾP TỪ HIỆN TRƯỜNG: ĐANG CỐ GẮNG LÀM NGƯỜI LỚN", subtext: "Nhưng vẫn muốn được lì xì và đi ngủ sớm", category: "LIVE NOW" },
  { headline: "THÔNG TIN MẬT: HÔM NAY VISUAL ĐANG Ở ĐỈNH CAO PHONG ĐỘ", subtext: "Camera thường cũng không làm khó được", category: "BREAKING NEWS" },
  { headline: "TIN KHẨN CẤP: ĐÃ ĐẾN GIỜ TỰ THƯỞNG CHO BẢN THÂN", subtext: "Chưa làm gì nhiều nhưng vẫn thấy xứng đáng", category: "TIN NÓNG" },
  { headline: "LIVE NOW: ĐANG ĐỢI AI ĐÓ RỦ ĐI CÀ PHÊ CHIỀU", subtext: "Lên đồ sẵn rồi chỉ thiếu người rủ", category: "LIVE NOW" },
  { headline: "BẢN TIN CUỐI NGÀY: MỌI CHUYỆN RỒI SẼ ỔN THÔI", subtext: "Còn nếu chưa ổn thì đi ngủ mai tính tiếp", category: "BREAKING NEWS" },
  { headline: "CẢNH BÁO NHẸ: AI XEM ẢNH NÀY XONG NHỚ THẢ TIM", subtext: "Không thả tim là tối nay mất ngủ đó", category: "TIN NÓNG" },
];

let _groqModelsCache = { ts: 0, ids: [] };

async function discoverGroqModels(apiKey) {
  const now = Date.now();
  if (_groqModelsCache.ids.length && now - _groqModelsCache.ts < 600000) {
    return _groqModelsCache.ids;
  }
  try {
    const res = await fetch("https://api.groq.com/openai/v1/models", {
      method: "GET",
      headers: { Authorization: `Bearer ${apiKey}` },
      signal: AbortSignal.timeout(6000),
    });
    if (!res.ok) return [];
    const data = await res.json().catch(() => null);
    const ids = Array.isArray(data?.data)
      ? data.data.map((m) => String(m?.id || "").trim()).filter(Boolean)
      : [];
    if (ids.length) {
      _groqModelsCache = { ts: now, ids };
    }
    return ids;
  } catch {
    return [];
  }
}

// [KHON168] Quote & Breaking News (/generateCaption): hỗ trợ sinh trích dẫn bằng Groq AI theo ảnh + prompt, fallback kho Quote/News.
async function generateCaptionWithGroq(promptText, imageBase64, hasSchema, schemaObj, apiKey, modelName) {
  const preferredVision = (modelName || "meta-llama/llama-4-scout-17b-16e-instruct").trim();
  const schemaHint = hasSchema
    ? `\n\nReturn ONLY raw valid JSON (no markdown, no explanation) matching: ${JSON.stringify(schemaObj || { quotes: [{ quote: "string", category: "pop_music|greek_philosophy|famous_modern_figures|film_and_tv|athlete", attribution: "string" }] })}`
    : "";
  const fullPrompt = `${promptText}${schemaHint}`;

  const callGroq = async (model, withImage, forceJson = hasSchema) => {
    const content = [{ type: "text", text: fullPrompt }];
    if (withImage && typeof imageBase64 === "string" && imageBase64.trim()) {
      let imgUrl = imageBase64.trim();
      if (!/^data:image\//i.test(imgUrl)) {
        imgUrl = `data:image/jpeg;base64,${imgUrl}`;
      }
      content.push({ type: "image_url", image_url: { url: imgUrl } });
    }
    const body = {
      model,
      messages: [{ role: "user", content }],
      temperature: 0.85,
      max_tokens: 1100,
    };
    if (forceJson) {
      body.response_format = { type: "json_object" };
    }
    const res = await fetch("https://api.groq.com/openai/v1/chat/completions", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${apiKey}`,
      },
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(12000),
    });
    if (!res.ok) {
      const errBody = await res.text().catch(() => "");
      if (forceJson && res.status === 400 && /json_validate_failed/i.test(errBody)) {
        return callGroq(model, withImage, false);
      }
      return { text: null, status: res.status, error: `${model}:${res.status}:${errBody.slice(0, 180)}` };
    }
    const json = await res.json().catch(() => null);
    const text = json?.choices?.[0]?.message?.content;
    return typeof text === "string" && text.trim()
      ? { text: text.trim(), status: 200, error: null }
      : { text: null, status: 200, error: `${model}:empty_content` };
  };

  const hasImg = typeof imageBase64 === "string" && imageBase64.trim().length > 0;
  const errs = [];
  if (hasImg) {
    const vis = await callGroq(preferredVision, true).catch((e) => ({ text: null, status: 0, error: `vis_exc:${String(e?.message || e)}` }));
    if (vis.text) return vis;
    errs.push(vis.error);
  }
  const txt = await callGroq("llama-3.3-70b-versatile", false).catch((e) => ({ text: null, status: 0, error: `txt_exc:${String(e?.message || e)}` }));
  if (txt.text) return txt;
  errs.push(txt.error);

  const avail = await discoverGroqModels(apiKey);
  const usable = avail.filter((id) => !/whisper|guard|tts|orpheus|safeguard|prompt-guard/i.test(id));
  const visAlt = hasImg
    ? usable.find((id) => /vision|scout|maverick|llama-4|pixtral|llava/i.test(id) && id !== preferredVision)
    : null;
  if (visAlt) {
    const r = await callGroq(visAlt, true).catch((e) => ({ text: null, error: `vis_alt_exc:${String(e?.message || e)}` }));
    if (r.text) return r;
    errs.push(r.error);
  }
  const txtAlt = usable.find(
    (id) => /llama|qwen|mixtral|gemma|gpt-oss|deepseek|kimi/i.test(id) && id !== "llama-3.3-70b-versatile"
  );
  if (txtAlt) {
    const r = await callGroq(txtAlt, false).catch((e) => ({ text: null, error: `txt_alt_exc:${String(e?.message || e)}` }));
    if (r.text) return r;
    errs.push(r.error);
  }
  return { text: null, error: errs.filter(Boolean).join(" | ") };
}

async function handleGenerateCaption(request, env = {}) {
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
  const promptText = typeof d.prompt === "string" ? d.prompt : "";
  const analyticsText = d.analytics ? JSON.stringify(d.analytics) : "";
  const metaText = `${promptText} ${analyticsText} ${d.style || ""} ${d.type || ""}`;
  const isQuote = /\bquote\b|trích dẫn|\bauthor\b/i.test(metaText) && !/breaking[_ -]*news|live[_ -]*now/i.test(analyticsText);
  const isNews = !isQuote && /breaking[_ -]*news|live[_ -]*now|tin nóng|headline/i.test(metaText || raw);
  const pickDistinctQuotes = (n) => {
    const pool = [...CAPTION_QUOTES];
    for (let i = pool.length - 1; i > 0; i--) {
      const j = Math.floor(Math.random() * (i + 1));
      [pool[i], pool[j]] = [pool[j], pool[i]];
    }
    return pool.slice(0, Math.max(1, Math.min(n, pool.length)));
  };
  const pickQuote = () => CAPTION_QUOTES[Math.floor(Math.random() * CAPTION_QUOTES.length)];
  const pickNews = () => CAPTION_NEWS[Math.floor(Math.random() * CAPTION_NEWS.length)];
  const pickedQuotes = pickDistinctQuotes(5);
  const pickedQuote = pickedQuotes[0];
  const pickedNews = pickNews();

  const resolveType = (s) => {
    if (!s || typeof s !== "object") return "string";
    if (Array.isArray(s.type)) return s.type.find((t) => t !== "null") || s.type[0] || "string";
    return s.type || (s.properties ? "object" : "string");
  };

  const unwrapSchema = (s) => {
    if (!s || typeof s !== "object") return s;
    const union = s.anyOf || s.oneOf;
    if (Array.isArray(union) && union.length) {
      const nonNull = union.find((u) => u && u.type !== "null");
      if (nonNull) return unwrapSchema(nonNull);
    }
    if (Array.isArray(s.allOf) && s.allOf.length) {
      const mergedProps = {};
      for (const part of s.allOf) {
        const u = unwrapSchema(part);
        if (u && u.properties && typeof u.properties === "object") {
          Object.assign(mergedProps, u.properties);
        }
      }
      if (Object.keys(mergedProps).length) {
        return { ...s, type: "object", properties: mergedProps };
      }
    }
    return s;
  };

  const defaultVal = (key, schema, qItem, nItem, itemIdx = 0) => {
    if (schema && Array.isArray(schema.enum) && schema.enum.length) {
      return schema.enum[itemIdx % schema.enum.length];
    }
    const t = resolveType(schema);
    if (t === "integer" || t === "number") return 100;
    if (t === "boolean") return true;
    if (key === "category") return isNews ? nItem.category : "famous_modern_figures";
    if (/^(author|author_name|attribution|source|by|writer|speaker|person|quoted_by|author_title)$/i.test(key)) {
      return qItem.author;
    }
    if (/^(subtext|subtitle|description|detail)$/i.test(key)) return isNews ? nItem.subtext : qItem.author;
    if (/^(headline|title)$/i.test(key)) return isNews ? nItem.headline : qItem.quote;
    return isNews ? nItem.headline : qItem.quote;
  };

  const buildFromSchema = (rawSchema, key, qItem = pickedQuote, nItem = pickedNews, itemIdx = 0) => {
    const s = unwrapSchema(rawSchema);
    if (!s || typeof s !== "object") return defaultVal(key, null, qItem, nItem, itemIdx);
    const t = resolveType(s);
    if (t === "array") {
      const minItems = Number(s.minItems && s.minItems.value !== undefined ? s.minItems.value : s.minItems) || (key === "quotes" ? 5 : 1);
      const count = Math.max(1, Math.min(minItems, 5));
      const distinct = pickDistinctQuotes(count);
      return Array.from({ length: count }, (_, idx) =>
        buildFromSchema(
          s.items || { type: "string" },
          key,
          idx === 0 ? qItem : distinct[idx % distinct.length],
          idx === 0 ? nItem : pickNews(),
          idx
        )
      );
    }
    if (t === "object" || (s.properties && typeof s.properties === "object")) {
      const out = {};
      for (const [k, v] of Object.entries(s.properties || {})) {
        out[k] = buildFromSchema(v, k, qItem, nItem, itemIdx);
      }
      return out;
    }
    return defaultVal(key, s, qItem, nItem, itemIdx);
  };

  const normalizeBySchema = (rawSchema, value, key, itemIdx = 0) => {
    const s = unwrapSchema(rawSchema);
    if (!s || typeof s !== "object") return value ?? defaultVal(key, null, pickedQuote, pickedNews, itemIdx);
    if (Array.isArray(s.enum) && s.enum.length) {
      return s.enum.includes(value) ? value : s.enum[itemIdx % s.enum.length];
    }
    const t = resolveType(s);
    if (t === "array") {
      const minItems = Number(s.minItems && s.minItems.value !== undefined ? s.minItems.value : s.minItems) || (key === "quotes" ? 5 : 1);
      const maxItems = Number(s.maxItems && s.maxItems.value !== undefined ? s.maxItems.value : s.maxItems) || minItems;
      const targetLen = Math.max(1, Math.min(Math.max(minItems, maxItems), 5));
      const arr = Array.isArray(value) ? value : [];
      const baseIdx = Math.floor(Math.random() * CAPTION_QUOTES.length);
      return Array.from({ length: targetLen }, (_, idx) => {
        if (idx < arr.length && arr[idx] !== undefined && arr[idx] !== null) {
          return normalizeBySchema(s.items || { type: "string" }, arr[idx], key, idx);
        }
        return buildFromSchema(
          s.items || { type: "string" },
          key,
          CAPTION_QUOTES[(baseIdx + idx) % CAPTION_QUOTES.length],
          pickNews(),
          idx
        );
      });
    }
    if (t === "object" || (s.properties && typeof s.properties === "object")) {
      const src = value && typeof value === "object" && !Array.isArray(value) ? value : {};
      const out = {};
      for (const [k, propSchema] of Object.entries(s.properties || {})) {
        out[k] = src[k] !== undefined && src[k] !== null
          ? normalizeBySchema(propSchema, src[k], k, itemIdx)
          : buildFromSchema(propSchema, k, pickedQuote, pickedNews, itemIdx);
      }
      return out;
    }
    if (t === "integer" || t === "number") {
      const n = Number(value);
      return Number.isFinite(n) ? (t === "integer" ? Math.round(n) : n) : defaultVal(key, s, pickedQuote, pickedNews, itemIdx);
    }
    if (t === "boolean") {
      return typeof value === "boolean" ? value : Boolean(value);
    }
    const str = typeof value === "string" ? value.trim() : "";
    return str || defaultVal(key, s, pickedQuote, pickedNews, itemIdx);
  };

  const summarizeSchema = (rawSchema, depth = 0) => {
    if (!rawSchema || typeof rawSchema !== "object" || depth > 4) return null;
    const s = unwrapSchema(rawSchema);
    const t = resolveType(s);
    if (t === "array") return [summarizeSchema(s.items || { type: "string" }, depth + 1)];
    if (t === "object" || (s.properties && typeof s.properties === "object")) {
      const obj = {};
      for (const [k, v] of Object.entries(s.properties || {}).slice(0, 20)) {
        obj[k] = summarizeSchema(v, depth + 1);
      }
      return obj;
    }
    return t;
  };

  const fmt = d && (d.response_format || d.responseFormat);
  const nested = fmt && typeof fmt === "object" ? fmt.json_schema || fmt : null;
  const hasSchema = Boolean(nested && nested.schema && typeof nested.schema === "object");
  const schemaSummary = hasSchema ? summarizeSchema(nested.schema) : null;

  let aiText = null;
  let aiJson = null;
  let groqError = null;
  const groqKey = String(env?.GROQ_API_KEY || "").trim();
  if (groqKey && promptText.trim()) {
    try {
      const groqRes = await generateCaptionWithGroq(
        promptText.trim(),
        d.image_base64 || d.imageBase64 || "",
        hasSchema,
        schemaSummary,
        groqKey,
        env?.GROQ_CAPTION_MODEL
      );
      aiText = groqRes && groqRes.text ? groqRes.text : null;
      groqError = groqRes && groqRes.error ? groqRes.error : null;
      if (aiText && hasSchema) {
        const cleaned = aiText.replace(/^```(?:json)?\s*|\s*```$/g, "").trim();
        const parsedAi = JSON.parse(cleaned);
        if (parsedAi && typeof parsedAi === "object" && !Array.isArray(parsedAi)) {
          aiJson = parsedAi;
        }
      }
    } catch (e) {
      aiJson = null;
      groqError = `parse_exc:${String(e?.message || e)}`;
    }
  } else if (!groqKey) {
    groqError = "missing_groq_key";
  }

  const schemaBuilt = hasSchema
    ? (aiJson ? normalizeBySchema(nested.schema, aiJson, "caption") : buildFromSchema(nested.schema, "caption"))
    : null;
  const captionValue = hasSchema
    ? JSON.stringify(schemaBuilt)
    : aiText && !hasSchema
      ? aiText.replace(/^["']|["']$/g, "")
      : isNews
        ? pickedNews.headline
        : pickedQuote.quote;

  const dataPayload =
    schemaBuilt && typeof schemaBuilt === "object" && !Array.isArray(schemaBuilt)
      ? { ...schemaBuilt, caption: captionValue, text: captionValue }
      : {
          caption: captionValue,
          text: captionValue,
          quote: pickedQuote.quote,
          author: pickedQuote.author,
          headline: pickedNews.headline,
          subtext: pickedNews.subtext,
          category: isNews ? pickedNews.category : "famous_modern_figures",
        };

  const wantsStream = /text\/event-stream/i.test(request.headers.get("Accept") || "");
  if (request.method === "POST") {
    lastCaptionShape = {
      ts: new Date().toISOString(),
      accept: request.headers.get("Accept") || "",
      contentType: request.headers.get("Content-Type") || "",
      bodyLength: raw.length,
      topKeys: parsed && typeof parsed === "object" ? Object.keys(parsed).slice(0, 20) : [],
      dataKeys: d && typeof d === "object" ? Object.keys(d).slice(0, 20) : [],
      model: typeof d.model === "string" ? d.model : "",
      analyticsKeys: d.analytics && typeof d.analytics === "object" ? Object.keys(d.analytics).slice(0, 20) : [],
      promptSnippet: promptText.slice(0, 300),
      hasSchema,
      schemaTree: schemaSummary,
      rawSchema: hasSchema ? nested.schema : null,
      groqUsed: Boolean(aiText || aiJson),
      groqError,
      isNews,
      wantsStream,
    };
    const cache = edgeCache();
    if (cache) {
      const dbgReq = new Request("https://gateway.khonahihi.workers.dev/__debug_caption_shape", { method: "GET" });
      const dbgRes = new Response(JSON.stringify({ ok: true, lastCaptionShape }), {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "public, max-age=3600" },
      });
      await cache.put(dbgReq, dbgRes).catch(() => {});
    }
  }

  const resultObj = hasSchema && schemaBuilt && typeof schemaBuilt === "object" && !Array.isArray(schemaBuilt)
    ? {
        status: 200,
        ...schemaBuilt,
        caption: captionValue,
        text: captionValue,
        data: dataPayload,
      }
    : {
        status: 200,
        caption: captionValue,
        text: captionValue,
        quote: pickedQuote.quote,
        author: pickedQuote.author,
        headline: pickedNews.headline,
        subtext: pickedNews.subtext,
        category: isNews ? pickedNews.category : "famous_modern_figures",
        ...(schemaBuilt && typeof schemaBuilt === "object" && !Array.isArray(schemaBuilt) ? schemaBuilt : {}),
        data: dataPayload,
      };
  const payload = JSON.stringify({ result: resultObj });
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

function renderFramesSelectorHtml() {
  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>KHON • Chọn Khung Frame Riêng</title>
  <style>
    :root{color-scheme:dark;--bg:#0b0f19;--card:#131a2a;--border:#26324d;--gold:#f59e0b;--green:#10b981;--text:#e2e8f0;--muted:#94a3b8}
    *{box-sizing:border-box}
    body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);padding:18px;line-height:1.5}
    .wrap{max-width:980px;margin:8px auto;display:grid;gap:14px}
    .card{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:18px;box-shadow:0 14px 36px rgba(0,0,0,.38)}
    .top{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap}
    h1{margin:0;font-size:21px;color:#fbbf24}
    .sub{margin:6px 0 12px;color:var(--muted);font-size:13px}
    .bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:12px}
    input[type=search]{flex:1;min-width:200px;padding:10px 12px;border-radius:10px;border:1px solid #334155;background:#0b1120;color:#fff;font-size:13.5px}
    .tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
    .tab{padding:6px 11px;border-radius:999px;border:1px solid #334155;background:#0b1120;color:#cbd5e1;font-size:12px;font-weight:600;cursor:pointer}
    .tab.active{background:rgba(245,158,11,.18);border-color:var(--gold);color:#fbbf24}
    .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(138px,1fr));gap:10px;max-height:54vh;overflow-y:auto;padding-right:4px}
    .item{position:relative;display:flex;flex-direction:column;gap:6px;padding:8px;border-radius:12px;background:#0b1120;border:2px solid #1e293b;cursor:pointer;text-align:center;color:inherit;transition:.15s}
    .item.sel{border-color:var(--green);background:rgba(16,185,129,.1)}
    .item img{width:100%;aspect-ratio:1/1;object-fit:contain;border-radius:8px;background:#070b14}
    .item .nm{font-size:11.5px;font-weight:600;color:#e2e8f0;line-height:1.25;word-break:break-word}
    .item .chk{position:absolute;top:8px;right:8px;width:20px;height:20px;border-radius:6px;background:rgba(15,23,42,.85);border:1px solid #475569;display:grid;place-items:center;font-size:12px;font-weight:800;color:#fff}
    .item.sel .chk{background:var(--green);border-color:var(--green);color:#052e16}
    .mod-box{background:#0b1120;border:1px solid #1e293b;border-radius:14px;padding:14px;display:grid;gap:10px}
    .btn-row{display:flex;gap:8px;flex-wrap:wrap}
    .btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;padding:10px 14px;border-radius:10px;border:1px solid #334155;background:#1e293b;color:#fff;font-weight:700;font-size:13px;cursor:pointer;text-decoration:none}
    .btn-green{background:#047857;border-color:#10b981;color:#fff}
    .btn-gold{background:linear-gradient(135deg,#f59e0b,#d97706);border-color:transparent;color:#0b0f19}
    .note{font-size:12.5px;color:#94a3b8;line-height:1.5}
    .toast{font-size:12.5px;color:#6ee7b7;min-height:18px}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="top">
        <h1>🖼️ Chọn Khung Frame Riêng</h1>
        <a class="btn" href="/">⬅️ Trang chủ</a>
      </div>
      <p class="sub">Tích chọn các khung 1 ảnh yêu thích để tạo module riêng gọn nhẹ (không ảnh hưởng Photobooth, AI, Quote của bản Full).</p>
      <div class="bar">
        <input id="q" type="search" placeholder="Tìm tên khung (ví dụ: shin, conan, gojo, chiikawa...)">
        <button class="btn" type="button" onclick="selectVisible(true)">✅ Chọn đang hiện</button>
        <button class="btn" type="button" onclick="clearAll()">🧹 Bỏ chọn (<span id="cnt">0</span>)</button>
      </div>
      <div class="tabs" id="tabs"></div>
      <div class="grid" id="grid"><div style="color:#94a3b8;font-size:13px">Đang tải danh sách khung...</div></div>
    </div>

    <div class="card">
      <div class="mod-box">
        <div class="note">
          <b>Hướng dẫn cài nhanh:</b> Giữ <code>khon.module</code> (Full) đang bật nếu muốn dùng AI/Photobooth. Cài bản <b>Dùng kèm Full</b> và đưa lên đầu danh sách Module trong Shadowrocket. Bản <b>Dùng độc lập</b> dành cho máy không dùng Full hoặc Shadowrocket bản cũ.
        </div>
        <div class="btn-row">
          <a class="btn btn-green" id="btnAddonInstall" href="#">Dùng kèm Full (giữ AI/Photobooth)</a>
          <button class="btn" type="button" onclick="copyUrl('addon')">Copy link dùng kèm Full</button>
        </div>
        <div class="btn-row">
          <a class="btn btn-gold" id="btnLiteInstall" href="#">Dùng độc lập (không Full)</a>
          <button class="btn" type="button" onclick="copyUrl('lite')">Copy link tách riêng</button>
        </div>
        <div class="toast" id="toast"></div>
      </div>
    </div>
  </div>
  <script>
    let ALL_ITEMS = [];
    let activeGroup = "all";
    const selected = new Set();

    function getModuleUrls() {
      const origin = location.origin;
      const ids = Array.from(selected).join(",");
      const q = ids ? "?frames=" + encodeURIComponent(ids) : "";
      return {
        addon: origin + "/khon-addon.module" + q,
        lite: origin + "/khon-lite.module" + q
      };
    }

    function updateLinks() {
      document.getElementById("cnt").textContent = String(selected.size);
      const urls = getModuleUrls();
      document.getElementById("btnAddonInstall").href = "shadowrocket://add/" + encodeURIComponent(urls.addon);
      document.getElementById("btnLiteInstall").href = "shadowrocket://add/" + encodeURIComponent(urls.lite);
    }

    function copyUrl(kind) {
      const urls = getModuleUrls();
      const u = kind === "addon" ? urls.addon : urls.lite;
      navigator.clipboard?.writeText(u).then(() => {
        document.getElementById("toast").textContent = "Đã sao chép link: " + u;
      }).catch(() => {
        prompt("Sao chép link module:", u);
      });
    }

    function filteredItems() {
      const term = (document.getElementById("q").value || "").trim().toLowerCase();
      return ALL_ITEMS.filter((it) => {
        if (activeGroup !== "all" && it.groupId !== activeGroup) return false;
        if (term && !it.name.toLowerCase().includes(term) && !it.id.toLowerCase().includes(term)) return false;
        return true;
      });
    }

    function renderGrid() {
      const grid = document.getElementById("grid");
      const list = filteredItems();
      grid.innerHTML = "";
      if (!list.length) {
        grid.innerHTML = '<div style="color:#94a3b8;font-size:13px">Không có khung phù hợp.</div>';
        return;
      }
      list.forEach((it) => {
        const el = document.createElement("button");
        el.type = "button";
        const isSel = selected.has(it.id);
        el.className = "item" + (isSel ? " sel" : "");
        el.innerHTML = '<span class="chk">' + (isSel ? "✓" : "") + '</span><img loading="lazy" alt=""><div class="nm"></div>';
        el.querySelector("img").src = it.imageUrl;
        el.querySelector(".nm").textContent = it.name;
        el.onclick = () => {
          if (selected.has(it.id)) selected.delete(it.id);
          else selected.add(it.id);
          updateLinks();
          renderGrid();
        };
        grid.appendChild(el);
      });
    }

    function selectVisible(on) {
      filteredItems().forEach((it) => { if (on) selected.add(it.id); });
      updateLinks();
      renderGrid();
    }

    function clearAll() {
      selected.clear();
      updateLinks();
      renderGrid();
    }

    function renderTabs(groups) {
      const tabs = document.getElementById("tabs");
      tabs.innerHTML = "";
      [{ id: "all", title: "Tất cả (" + ALL_ITEMS.length + ")" }, ...groups].forEach((g) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "tab" + (activeGroup === g.id ? " active" : "");
        b.textContent = g.title;
        b.onclick = () => { activeGroup = g.id; renderTabs(groups); renderGrid(); };
        tabs.appendChild(b);
      });
    }

    document.getElementById("q").addEventListener("input", renderGrid);
    updateLinks();

    fetch("/frames/catalog").then((r) => r.json()).then((d) => {
      ALL_ITEMS = Array.isArray(d && d.items) ? d.items : [];
      const groups = Array.isArray(d && d.groups) ? d.groups : [];
      renderTabs(groups);
      renderGrid();
    }).catch(() => {
      document.getElementById("grid").innerHTML = '<div style="color:#fca5a5;font-size:13px">Không tải được danh sách khung.</div>';
    });
  </script>
</body>
</html>`;
}

function renderIdolSelfieHtml() {
  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>KHON • Idol Selfie cùng J97 (Jack)</title>
  <style>
    :root{color-scheme:dark;--bg:#0b0f19;--card:#131a2a;--border:#26324d;--gold:#f59e0b;--text:#e2e8f0;--muted:#94a3b8}
    *{box-sizing:border-box}
    body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);padding:18px;line-height:1.5}
    .wrap{max-width:860px;margin:10px auto;display:grid;gap:16px}
    .card{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:20px;box-shadow:0 14px 36px rgba(0,0,0,.38)}
    .top{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}
    h1{margin:0;font-size:22px;color:#fbbf24}
    .pill{font-size:12px;font-weight:700;padding:4px 10px;border-radius:999px;background:rgba(16,185,129,.14);border:1px solid rgba(16,185,129,.35);color:#6ee7b7}
    .sub{margin:0 0 14px;color:var(--muted);font-size:13.5px}
    .idol-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:12px}
    .idol-card{display:flex;gap:12px;align-items:center;padding:12px;border-radius:14px;background:#0b1120;border:2px solid #1e293b;cursor:pointer;text-align:left;color:inherit;transition:.2s}
    .idol-card.active{border-color:var(--gold);background:rgba(245,158,11,.08)}
    .idol-card img{width:64px;height:64px;border-radius:12px;object-fit:contain;background:#111827;border:1px solid #334155;flex-shrink:0}
    .idol-name{font-weight:700;font-size:14px;color:#fff}
    .idol-desc{font-size:12px;color:var(--muted);margin-top:2px}
    .controls{display:flex;gap:10px;flex-wrap:wrap;margin-top:14px}
    .btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;padding:11px 16px;border-radius:12px;border:1px solid #334155;background:#1e293b;color:#fff;font-weight:700;font-size:13.5px;cursor:pointer;text-decoration:none}
    .btn-primary{background:linear-gradient(135deg,#f59e0b,#d97706);border-color:transparent;color:#0b0f19}
    .btn-blue{background:#2563eb;border-color:#2563eb;color:#fff}
    .btn:disabled{opacity:.5;cursor:not-allowed}
    .preview-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;margin-top:14px}
    .preview-box{background:#0b1120;border:1px solid #1e293b;border-radius:14px;padding:12px;text-align:center}
    .preview-box h3{margin:0 0 8px;font-size:13px;color:#cbd5e1}
    .preview-box img{width:100%;max-height:420px;object-fit:contain;border-radius:10px;background:#070b14;display:none}
    .empty{padding:48px 12px;color:#64748b;font-size:13px}
    .status{margin-top:10px;font-size:13px;color:#93c5fd;min-height:20px}
    .err{color:#fca5a5}
    @media (max-width:640px){.preview-grid{grid-template-columns:1fr}}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <div class="top">
        <h1>📸 Idol Selfie</h1>
        <span class="pill">Pillow + OpenCV • Không dùng AI</span>
      </div>
      <p class="sub">Chọn mẫu idol PNG tách nền, chụp hoặc tải ảnh cá nhân để ghép selfie tự nhiên và tải về ngay.</p>
      <div class="idol-grid" id="idolGrid"></div>
      <div class="controls">
        <label class="btn btn-blue">📷 Chụp ảnh selfie<input id="camInput" type="file" accept="image/*" capture="user" hidden></label>
        <label class="btn">🖼️ Chọn ảnh từ máy<input id="fileInput" type="file" accept="image/*" hidden></label>
        <button class="btn btn-primary" id="composeBtn" type="button" disabled>✨ Ghép ảnh cùng Idol</button>
        <a class="btn" id="downloadBtn" href="#" download="khon-idol-selfie.png" style="display:none">⬇️ Tải ảnh về</a>
        <a class="btn" href="/">⬅️ Trang chủ</a>
      </div>
      <div class="status" id="statusTxt"></div>
      <div class="preview-grid">
        <div class="preview-box">
          <h3>Ảnh cá nhân của bạn</h3>
          <div class="empty" id="srcEmpty">Chưa chọn ảnh</div>
          <img id="srcPreview" alt="Ảnh gốc">
        </div>
        <div class="preview-box">
          <h3>Kết quả ghép cùng Idol</h3>
          <div class="empty" id="resEmpty">Chờ ghép ảnh</div>
          <img id="resPreview" alt="Kết quả Idol Selfie">
        </div>
      </div>
    </div>
  </div>
  <script>
    const FALLBACK = [{
      id: "ai_idol_jack",
      name: "Selfie cùng J97 (Jack)",
      thumbnail: "/idol-thumb/ai_idol_jack.png",
      description: "Ảnh PNG tách nền • Ghép selfie tự nhiên"
    }];
    let selectedId = "ai_idol_jack";
    let imageBase64 = "";

    function renderCatalog(items) {
      const grid = document.getElementById("idolGrid");
      grid.innerHTML = "";
      items.forEach((item, idx) => {
        if (idx === 0 && !items.some((x) => x.id === selectedId)) selectedId = item.id;
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "idol-card" + (item.id === selectedId ? " active" : "");
        btn.innerHTML = '<img src="' + item.thumbnail + '" alt=""><div><div class="idol-name"></div><div class="idol-desc"></div></div>';
        btn.querySelector(".idol-name").textContent = item.name || item.id;
        btn.querySelector(".idol-desc").textContent = item.description || "Idol Selfie PNG";
        btn.onclick = () => { selectedId = item.id; renderCatalog(items); };
        grid.appendChild(btn);
      });
    }

    fetch("/idol/catalog").then((r) => r.json()).then((d) => {
      renderCatalog(Array.isArray(d && d.items) && d.items.length ? d.items : FALLBACK);
    }).catch(() => renderCatalog(FALLBACK));

    function handlePick(file) {
      if (!file) return;
      const status = document.getElementById("statusTxt");
      status.className = "status";
      status.textContent = "Đang chuẩn bị ảnh...";
      const reader = new FileReader();
      reader.onload = () => {
        const img = new Image();
        img.onload = () => {
          const maxSide = 1280;
          const scale = Math.min(1, maxSide / Math.max(img.width, img.height));
          const w = Math.max(64, Math.round(img.width * scale));
          const h = Math.max(64, Math.round(img.height * scale));
          const canvas = document.createElement("canvas");
          canvas.width = w;
          canvas.height = h;
          canvas.getContext("2d").drawImage(img, 0, 0, w, h);
          const dataUrl = canvas.toDataURL("image/jpeg", 0.92);
          imageBase64 = dataUrl;
          const srcImg = document.getElementById("srcPreview");
          srcImg.src = dataUrl;
          srcImg.style.display = "block";
          document.getElementById("srcEmpty").style.display = "none";
          document.getElementById("composeBtn").disabled = false;
          status.textContent = "Ảnh đã sẵn sàng. Bấm 'Ghép ảnh cùng Idol'.";
        };
        img.src = String(reader.result || "");
      };
      reader.readAsDataURL(file);
    }

    document.getElementById("camInput").addEventListener("change", (e) => handlePick(e.target.files[0]));
    document.getElementById("fileInput").addEventListener("change", (e) => handlePick(e.target.files[0]));

    document.getElementById("composeBtn").addEventListener("click", async () => {
      if (!imageBase64) return;
      const btn = document.getElementById("composeBtn");
      const status = document.getElementById("statusTxt");
      const dl = document.getElementById("downloadBtn");
      btn.disabled = true;
      dl.style.display = "none";
      status.className = "status";
      status.textContent = "Đang ghép ảnh cùng idol bằng Pillow/OpenCV...";
      try {
        const res = await fetch("/idol/compose", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ presetId: selectedId, imageBase64 })
        });
        const data = await res.json();
        if (!res.ok || !data || !data.imageUrl) {
          throw new Error((data && data.error && data.error.message) || "Ghép ảnh thất bại.");
        }
        const outUrl = data.imageUrl;
        const resImg = document.getElementById("resPreview");
        resImg.src = outUrl;
        resImg.style.display = "block";
        document.getElementById("resEmpty").style.display = "none";
        dl.href = outUrl + (outUrl.includes("?") ? "&" : "?") + "download=1";
        dl.download = selectedId + ".png";
        dl.style.display = "inline-flex";
        status.textContent = "Xong! Bạn có thể xem trước hoặc tải ảnh về máy.";
      } catch (err) {
        status.className = "status err";
        status.textContent = String(err && err.message ? err.message : err);
      } finally {
        btn.disabled = false;
      }
    });
  </script>
</body>
</html>`;
}

function renderUsageHtml(data) {
  const esc = (s) =>
    String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  const totals = data.totals || {};
  const limits = data.limits || {};
  const devices = Array.isArray(data.devices) ? data.devices : [];
  const history = Array.isArray(data.history) ? data.history : [];
  const selectedDate = String(data.date || "");
  const isToday = !data.today || selectedDate === data.today;
  const dateQuery = selectedDate ? `?date=${encodeURIComponent(selectedDate)}` : "";
  const historyHtml = history.length
    ? history
        .map((h) => {
          const active = h.date === selectedDate;
          const style = active
            ? "background:#1e3a8a;border-color:#60a5fa;color:#fff;font-weight:700"
            : "";
          return `<a class="date-pill" href="/usage?date=${encodeURIComponent(h.date)}" style="${style}">${esc(h.date)} <span style="opacity:.8">(${h.ai ?? 0} AI • ${h.photobooth ?? 0} PTB • ${h.devices ?? 0} máy)</span></a>`;
        })
        .join("")
    : `<span style="color:#64748b;font-size:12px">Chưa có lịch sử các ngày trước.</span>`;
  const rows = devices.length
    ? devices
        .map((d) => {
          const aiLim = d.aiLimit ?? limits.ai ?? "-";
          const pbLim = d.photoboothLimit ?? limits.photobooth ?? "-";
          const presetEntries = d.presets && typeof d.presets === "object" ? Object.entries(d.presets) : [];
          const presetHtml = presetEntries.length
            ? presetEntries.map(([name, cnt]) => `<span class="tag">${esc(name)} ×${cnt}</span>`).join(" ")
            : `<span style="color:#64748b">-</span>`;
          return `<tr><td><code>${esc(d.deviceKey)}</code></td><td><b>${d.aiUsed}</b> / ${aiLim}</td><td><b>${d.photoboothUsed}</b> / ${pbLim}</td><td>${presetHtml}</td></tr>`;
        })
        .join("")
    : `<tr><td colspan="4" style="text-align:center;color:#94a3b8">Chưa có lượt sử dụng nào trong ngày ${esc(selectedDate)}.</td></tr>`;

  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>KHON • Thống Kê Lượt Sử Dụng</title>
  <style>
    :root{color-scheme:dark}
    body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0b0f19;color:#e2e8f0;padding:20px;line-height:1.5}
    .wrap{max-width:740px;margin:12px auto}
    .card{background:#131a2a;border:1px solid #26324d;border-radius:18px;padding:20px;box-shadow:0 12px 32px rgba(0,0,0,.35)}
    h1{margin:0 0 6px;font-size:21px;color:#fbbf24}
    .sub{margin:0 0 16px;color:#94a3b8;font-size:13px}
    .grid{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-bottom:16px}
    .stat{background:#0b1120;border:1px solid #1e293b;border-radius:12px;padding:12px;text-align:center}
    .stat .num{font-size:24px;font-weight:800;color:#38bdf8}
    .stat .lbl{font-size:12px;color:#94a3b8}
    .history-box{margin-bottom:16px;padding:12px;background:#0b1120;border:1px solid #1e293b;border-radius:12px}
    .history-title{font-size:12.5px;font-weight:700;color:#cbd5e1;margin:0 0 8px}
    .history-list{display:flex;flex-wrap:wrap;gap:6px;max-height:150px;overflow-y:auto}
    .date-pill{display:inline-block;padding:5px 10px;border-radius:8px;background:#131a2a;border:1px solid #334155;color:#cbd5e1;font-size:12px;text-decoration:none}
    table{width:100%;border-collapse:collapse;font-size:13px;background:#0b1120;border-radius:12px;overflow:hidden}
    th,td{padding:10px 12px;border-bottom:1px solid #1e293b;text-align:left}
    th{color:#94a3b8;font-weight:600;background:#0f172a}
    code{color:#93c5fd;font-size:12px;word-break:break-all}
    .tag{display:inline-block;margin:2px 4px 2px 0;padding:2px 7px;border-radius:6px;background:#1e293b;border:1px solid #334155;color:#cbd5e1;font-size:11.5px}
    .actions{display:flex;gap:10px;margin-top:14px;flex-wrap:wrap}
    .btn{padding:10px 14px;border-radius:10px;text-decoration:none;font-weight:700;font-size:13px;background:#1e293b;color:#e2e8f0;border:1px solid #334155}
    .btn-primary{background:#2563eb;border-color:#2563eb;color:#fff}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>📊 Lượt sử dụng ${isToday ? "hôm nay" : "ngày"} (${esc(selectedDate)})</h1>
      <p class="sub">Giới hạn mặc định: <b>${limits.ai ?? 15} AI/ngày</b> • <b>${limits.photobooth ?? 10} Photobooth/ngày</b> (chỉ trừ khi thành công).</p>
      <div class="history-box">
        <div class="history-title">📅 Danh sách các ngày từ trước đến nay (${history.length} ngày)</div>
        <div class="history-list">${historyHtml}</div>
      </div>
      <div class="grid">
        <div class="stat"><div class="num">${totals.ai ?? 0}</div><div class="lbl">Tổng lượt AI</div></div>
        <div class="stat"><div class="num">${totals.photobooth ?? 0}</div><div class="lbl">Tổng lượt PTB</div></div>
        <div class="stat"><div class="num">${totals.devices ?? 0}</div><div class="lbl">Số máy đã dùng</div></div>
      </div>
      <table>
        <thead><tr><th>Người dùng / Thiết bị</th><th>AI đã dùng</th><th>Photobooth đã dùng</th><th>Đã sử dụng gì</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="actions">
        <a class="btn btn-primary" href="/usage${dateQuery}">🔄 Làm mới</a>
        <a class="btn" href="/v1/usage${dateQuery}">{} Xem JSON (/v1/usage)</a>
        <a class="btn" href="/">⬅️ Trang chủ</a>
        <form method="POST" action="/usage/logout" style="margin:0"><button class="btn" type="submit" style="cursor:pointer;background:rgba(239,68,68,.18);border-color:rgba(239,68,68,.4);color:#fca5a5">🚪 Đăng xuất</button></form>
      </div>
    </div>
  </div>
</body>
</html>`;
}

function getUsageSecret(env) {
  return String(env.USAGE_PASSWORD || env.ADMIN_PASSWORD || env.STUDIO_ADMIN_TOKEN || env.APP_ACCESS_TOKEN || "").trim();
}

async function verifyUsageSession(request, env) {
  const secret = getUsageSecret(env);
  if (!secret) return { configured: false, ok: false };
  const cookieHeader = request.headers.get("Cookie") || "";
  const match = cookieHeader.match(/(?:^|;\s*)khon_usage=([^;]+)/);
  if (!match) return { configured: true, ok: false };
  const raw = decodeURIComponent(match[1]);
  const dot = raw.indexOf(".");
  if (dot <= 0) return { configured: true, ok: false };
  const expStr = raw.slice(0, dot);
  const sig = raw.slice(dot + 1);
  const exp = Number(expStr);
  if (!Number.isFinite(exp) || exp <= Math.floor(Date.now() / 1000)) {
    return { configured: true, ok: false };
  }
  const expectedSig = await signHmacSha256(secret, `usage:${expStr}`);
  return { configured: true, ok: timingSafeEqual(sig, expectedSig) };
}

function renderUsageLoginHtml(errorMsg = "", configured = true) {
  const esc = (s) => String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  return `<!doctype html>
<html lang="vi">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>KHON • Xác Thực Thống Kê</title>
  <style>
    :root{color-scheme:dark}
    body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0b0f19;color:#e2e8f0;display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px}
    .card{width:100%;max-width:400px;background:#131a2a;border:1px solid #26324d;border-radius:18px;padding:24px;box-shadow:0 16px 40px rgba(0,0,0,.4)}
    h1{margin:0 0 6px;font-size:20px;color:#fbbf24}
    .sub{margin:0 0 18px;font-size:13px;color:#94a3b8}
    input{width:100%;box-sizing:border-box;padding:12px 14px;border-radius:10px;border:1px solid #334155;background:#0b1120;color:#fff;font-size:14px;margin-bottom:12px}
    button{width:100%;padding:12px;border-radius:10px;border:0;background:linear-gradient(135deg,#f59e0b,#d97706);color:#0b0f19;font-weight:700;font-size:14px;cursor:pointer}
    .err{background:rgba(239,68,68,.15);border:1px solid rgba(239,68,68,.4);color:#fca5a5;padding:10px 12px;border-radius:10px;font-size:13px;margin-bottom:12px}
    .back{display:inline-block;margin-top:14px;color:#94a3b8;font-size:13px;text-decoration:none}
  </style>
</head>
<body>
  <div class="card">
    <h1>🔒 Thống Kê Riêng Tư</h1>
    <p class="sub">Chỉ chủ sở hữu mới có thể xem chi tiết lượt dùng &amp; lịch sử filter.</p>
    ${!configured ? `<div class="err">Chưa cấu hình <code>USAGE_PASSWORD</code> trên Worker. Hãy chạy: <code>npx wrangler secret put USAGE_PASSWORD</code></div>` : ""}
    ${errorMsg ? `<div class="err">${esc(errorMsg)}</div>` : ""}
    ${configured ? `<form method="POST" action="/usage/login">
      <input type="password" name="password" placeholder="Nhập mật khẩu xem thống kê..." required autofocus>
      <button type="submit">Mở thống kê</button>
    </form>` : ""}
    <a class="back" href="/">⬅️ Quay lại trang chủ</a>
  </div>
</body>
</html>`;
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
            "Content-Type, Authorization, X-Khon-Token, X-Khon-Request-Id, X-Khon-Capture-Id, X-Khon-Shot-Index, X-Khon-Filter-Id, X-Khon-Prompt, X-Khon-Locket-User, X-Khon-Locket-Uid, X-Chunn-Request-Id, X-Chunn-Capture-Id, X-Chunn-Shot-Index, X-Chunn-Filter-Id, X-Chunn-Prompt",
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

    if (path === "/usage" && request.method === "GET") {
      try {
        const auth = await verifyUsageSession(request, env);
        if (!auth.configured || !auth.ok) {
          return new Response(renderUsageLoginHtml("", auth.configured), {
            status: 200,
            headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
          });
        }
        const apiRes = await forwardToVps(request, env, `/v1/usage${url.search}`, null, ctx);
        if (!apiRes.ok) {
          const errText = await apiRes.text().catch(() => "");
          return jsonError(apiRes.status || 502, "usage_backend_error", errText.slice(0, 300) || "Backend trả lỗi khi lấy thống kê.");
        }
        const data = await apiRes.json();
        return new Response(renderUsageHtml(data), {
          status: 200,
          headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
        });
      } catch (err) {
        return jsonError(500, "usage_worker_error", String((err && err.message) || err || "Lỗi nội bộ /usage"));
      }
    }

    if (path === "/usage/login" && request.method === "POST") {
      const secret = getUsageSecret(env);
      if (!secret) {
        return new Response(renderUsageLoginHtml("", false), {
          status: 503,
          headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
        });
      }
      const form = await request.formData().catch(() => null);
      const pw = String((form && form.get("password")) || "");
      if (!pw || !timingSafeEqual(pw, secret)) {
        return new Response(renderUsageLoginHtml("Mật khẩu không đúng.", true), {
          status: 401,
          headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
        });
      }
      const exp = Math.floor(Date.now() / 1000) + 12 * 3600;
      const sig = await signHmacSha256(secret, `usage:${exp}`);
      const cookieVal = encodeURIComponent(`${exp}.${sig}`);
      return new Response(null, {
        status: 303,
        headers: {
          Location: "/usage",
          "Set-Cookie": `khon_usage=${cookieVal}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=43200`,
          "Cache-Control": "no-store",
        },
      });
    }

    if (path === "/usage/logout" && request.method === "POST") {
      return new Response(null, {
        status: 303,
        headers: {
          Location: "/usage",
          "Set-Cookie": "khon_usage=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0",
          "Cache-Control": "no-store",
        },
      });
    }

    if (path === "/debug/caption-shape" && request.method === "GET") {
      let shapeData = lastCaptionShape;
      if (!shapeData) {
        const cache = edgeCache();
        if (cache) {
          const cached = await cache.match(new Request("https://gateway.khonahihi.workers.dev/__debug_caption_shape", { method: "GET" }));
          if (cached) {
            try {
              const parsedDbg = await cached.json();
              shapeData = parsedDbg.lastCaptionShape || null;
            } catch {}
          }
        }
      }
      return new Response(JSON.stringify({ ok: true, lastCaptionShape: shapeData }), {
        status: 200,
        headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if (path === "/frames" && (request.method === "GET" || request.method === "HEAD")) {
      return new Response(request.method === "HEAD" ? null : renderFramesSelectorHtml(), {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if (path === "/frames/catalog" && request.method === "GET") {
      try {
        const [fgRes, gfRes] = await Promise.all([
          fetch("https://raw.githubusercontent.com/khonahihi/khon168/main/js/forceGold.js", {
            cf: { cacheTtl: 180, cacheEverything: true },
          }),
          fetch("https://api.github.com/repos/khonahihi/khon168/contents/images/group_frames", {
            headers: { "User-Agent": "khon168-worker", Accept: "application/vnd.github+json" },
            cf: { cacheTtl: 180, cacheEverything: true },
          }).catch(() => null),
        ]);
        const fgText = fgRes.ok ? await fgRes.text() : "";
        const itemMap = new Map();
        const defRe = /makePhotoboothFilter\(\s*"([^"]+)"\s*,\s*"([^"]+)"\s*,\s*"(https:\/\/[^"]+)"/g;
        let m;
        while ((m = defRe.exec(fgText)) !== null) {
          itemMap.set(m[1], { id: m[1], name: m[2], imageUrl: m[3] });
        }
        const targetGroups = [
          { id: "group_frames", title: "Khung Xinh Hết Cứu 🎀" },
          { id: "group_single_frame", title: "Khung Viền Hot Trend 🖼️" },
          { id: "group_trend_comment_tiktok", title: "Cư Dân Mạng Nói Gì 💬" },
          { id: "group_trend", title: "Trend Hot 🔥" },
        ];
        const items = [];
        const seen = new Set();
        for (const tg of targetGroups) {
          const gRe = new RegExp(`id:\\s*"${tg.id}"[\\s\\S]*?filter_ids:\\s*\\[([^\\]]*)\\]`);
          const gm = fgText.match(gRe);
          if (!gm) continue;
          const idRe = /"([^"]+)"/g;
          let im;
          while ((im = idRe.exec(gm[1])) !== null) {
            const fid = im[1];
            if (seen.has(fid)) continue;
            const info = itemMap.get(fid);
            if (!info) continue;
            if (/^pb_khung[234]_/.test(fid)) continue;
            seen.add(fid);
            items.push({ ...info, groupId: tg.id });
          }
        }
        if (gfRes && gfRes.ok) {
          const gfFiles = await gfRes.json().catch(() => null);
          if (Array.isArray(gfFiles)) {
            for (const f of gfFiles) {
              const fname = String(f?.name || "");
              if (!fname.endsWith(".png")) continue;
              const fid = fname.slice(0, -4);
              if (seen.has(fid)) continue;
              seen.add(fid);
              const nice = fid
                .replace(/^(?:pb_khung1_|frame_)/, "")
                .replace(/-[0-9a-f]{6,10}$/i, "")
                .replace(/_/g, " ")
                .replace(/\b\w/g, (c) => c.toUpperCase());
              items.push({
                id: fid,
                name: nice || fid,
                imageUrl: f.download_url || `${GITHUB_RAW_BASE}/images/group_frames/${encodeURIComponent(fname)}`,
                groupId: "group_frames",
              });
            }
          }
        }
        return new Response(JSON.stringify({ ok: true, count: items.length, groups: targetGroups, items }), {
          status: 200,
          headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "public, max-age=180" },
        });
      } catch (err) {
        return jsonError(502, "frames_catalog_error", String(err?.message || err || "Không đọc được danh sách khung."));
      }
    }

    if (path === "/js/khonAddon.js" && (request.method === "GET" || request.method === "HEAD")) {
      const frameParam = (url.searchParams.get("frame") || url.searchParams.get("frames") || "").trim();
      const jsBody = `(function(){try{if(typeof $persistentStore!=="undefined"){$persistentStore.write(${JSON.stringify(frameParam)},"khon_widget_frame_url");}}catch(e){}$done({});})();`;
      return new Response(request.method === "HEAD" ? null : jsBody, {
        status: 200,
        headers: { "Content-Type": "application/javascript; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if (path === "/khon-addon.module" && (request.method === "GET" || request.method === "HEAD")) {
      const frameParam = (url.searchParams.get("frame") || url.searchParams.get("frames") || "").trim();
      const origin = (env.GATEWAY_ORIGIN || url.origin).replace(/\/+$/, "");
      const scriptUrl = frameParam
        ? `${origin}/js/khonAddon.js?frame=${encodeURIComponent(frameParam)}`
        : `${origin}/js/khonAddon.js`;
      const mod = [
        "#!name=Khon Khung Widget (Addon)",
        "#!desc=Dùng kèm khon.module Full: đổi khung giao diện Widget mà vẫn giữ nguyên AI, Photobooth & Quote. Đưa lên đầu danh sách Module.",
        "#!author=Khon",
        "",
        "[MITM]",
        "hostname = %APPEND% firebaseremoteconfig.googleapis.com",
        "",
        "[Script]",
        `khon_frames_addon = type=http-request,pattern=^https:\\/\\/firebaseremoteconfig\\.googleapis\\.com\\/.+,script-path=${scriptUrl},requires-body=false,timeout=15`,
        "",
      ].join("\n");
      return new Response(request.method === "HEAD" ? null : mod, {
        status: 200,
        headers: {
          "Content-Type": "text/plain; charset=utf-8",
          "Content-Disposition": 'inline; filename="khon-addon.module"',
          "Cache-Control": "no-store",
        },
      });
    }

    if (path === "/khon-lite.module" && (request.method === "GET" || request.method === "HEAD")) {
      const frameParam = (url.searchParams.get("frame") || url.searchParams.get("frames") || "").trim();
      const origin = (env.GATEWAY_ORIGIN || url.origin).replace(/\/+$/, "");
      const scriptUrl = frameParam
        ? `${origin}/js/khonAddon.js?frame=${encodeURIComponent(frameParam)}`
        : `${origin}/js/khonAddon.js`;
      const mod = [
        "#!name=Khon Khung & Caption (Lite)",
        "#!desc=Dùng độc lập: Khung 1 ảnh tự chọn + Custom Captions + Lốc két gôn (không dùng AI/Photobooth).",
        "#!author=Khon",
        "",
        "[General]",
        "force-http-engine-hosts = %APPEND% firebaseremoteconfig.googleapis.com:443, api.revenuecat.com:443, api.rc-backup.com:443",
        "",
        "[MITM]",
        "hostname = %APPEND% firebaseremoteconfig.googleapis.com, api.revenuecat.com, api.rc-backup.com",
        "",
        "[Script]",
        `khon_frames_addon = type=http-request,pattern=^https:\\/\\/firebaseremoteconfig\\.googleapis\\.com\\/.+,script-path=${scriptUrl},requires-body=false,timeout=15`,
        "revenuecat = type=http-response,pattern=^https:\\/\\/api\\.(revenuecat|rc-backup)\\.com\\/.+\\/(receipts|subscribers\\/[^/?]+)(?:\\?.*)?$,script-path=https://raw.githubusercontent.com/khonahihi/khon168/main/js/revenuecat_multi.js,requires-body=true,max-size=-1,timeout=60",
        "deleteHeader = type=http-request,pattern=^https:\\/\\/(api\\.revenuecat\\.com|api\\.rc-backup\\.com|firebaseremoteconfig\\.googleapis\\.com)\\/.+,script-path=https://raw.githubusercontent.com/khonahihi/khon168/main/js/header.js,timeout=60",
        "locket_rc = type=http-response,pattern=^https:\\/\\/firebaseremoteconfig\\.googleapis\\.com\\/.+,script-path=https://raw.githubusercontent.com/khonahihi/khon168/main/js/forceGold.js,requires-body=true,max-size=-1,timeout=60",
        "",
        "[Header Rewrite]",
        "http-request ^https?:\\/\\/api\\.(revenuecat|rc-backup)\\.com\\/.+\\/(receipts$|subscribers(\\/.*)?\\/?) header-del If-None-Match",
        "http-request ^https?:\\/\\/firebaseremoteconfig\\.googleapis\\.com\\/.+ header-del If-None-Match",
        "http-request ^https?:\\/\\/firebaseremoteconfig\\.googleapis\\.com\\/.+ header-del X-Goog-If-None-Match",
        "",
      ].join("\n");
      return new Response(request.method === "HEAD" ? null : mod, {
        status: 200,
        headers: {
          "Content-Type": "text/plain; charset=utf-8",
          "Content-Disposition": 'inline; filename="khon-lite.module"',
          "Cache-Control": "no-store",
        },
      });
    }

    if (path === "/idol" && (request.method === "GET" || request.method === "HEAD")) {
      return new Response(request.method === "HEAD" ? null : renderIdolSelfieHtml(), {
        status: 200,
        headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" },
      });
    }

    if (path === "/idol/catalog" && request.method === "GET") {
      return forwardToVps(request, env, "/v1/idol/catalog", null, ctx);
    }

    if (path === "/idol/compose" && request.method === "POST") {
      const clen = Number(request.headers.get("Content-Length") || "0");
      if (clen > CAPTION_MAX_BODY_BYTES) {
        return jsonError(413, "request_too_large", "Ảnh vượt quá giới hạn 5MB.");
      }
      const bodyBuf = await request.arrayBuffer();
      if (bodyBuf.byteLength > CAPTION_MAX_BODY_BYTES) {
        return jsonError(413, "request_too_large", "Ảnh vượt quá giới hạn 5MB.");
      }
      return forwardToVps(request, env, "/v1/idol/compose", bodyBuf, ctx);
    }

    if (path.startsWith("/idol-thumb/") && (request.method === "GET" || request.method === "HEAD")) {
      return forwardToVps(request, env, `${path}${url.search}`, null, ctx);
    }

    if ((path.startsWith("/images/") || path.startsWith("/pb-result/")) && (request.method === "GET" || request.method === "HEAD")) {
      const prefix = path.startsWith("/images/") ? "/images/" : "/pb-result/";
      const filename = path.slice(prefix.length);
      return handleGetImage(request, env, filename, ctx);
    }

    const isUsageSession = path === "/v1/usage" && (await verifyUsageSession(request, env)).ok;
    if (!verifyClientAuth(request, env) && !isUsageSession) {
      return jsonError(401, "unauthorized", "Token truy cập API Gateway không hợp lệ.");
    }

    if (path === "/generateCaption") {
      return handleGenerateCaption(request, env);
    }

    const allowedRoutes = [
      "/v1/presets",
      "/v1/usage",
      "/v1/idol/catalog",
      "/v1/idol/compose",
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
      const maxBytes = path === "/v1/idol/compose" ? CAPTION_MAX_BODY_BYTES : MAX_BODY_BYTES;
      const clen = Number(request.headers.get("Content-Length") || "0");
      if (clen > maxBytes) {
        return jsonError(413, "request_too_large", "Payload vượt quá giới hạn.");
      }
      bodyBuffer = await request.arrayBuffer();
      if (bodyBuffer.byteLength > maxBytes) {
        return jsonError(413, "request_too_large", "Payload vượt quá giới hạn.");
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
