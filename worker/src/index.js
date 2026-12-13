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
      <string>DNS chống thu hồi Locket Gold qua Cloudflare DoH 24/7 (KHON168).</string>
      <key>PayloadDisplayName</key>
      <string>KHON168 Anti-Revoke DNS</string>
      <key>PayloadIdentifier</key>
      <string>com.khon168.dns.antirevoke</string>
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
  <string>Hồ sơ DNS chống thu hồi Locket Gold &amp; Remote Config cho KHON168.</string>
  <key>PayloadDisplayName</key>
  <string>KHON168 Anti-Revoke DNS 👑</string>
  <key>PayloadIdentifier</key>
  <string>com.khon168.profile.dns</string>
  <key>PayloadOrganization</key>
  <string>KHON168</string>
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
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>KHON168 • Tải DNS &amp; Module Locket</title>
  <style>
    :root{color-scheme:dark}
    body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0b0f19;color:#e2e8f0;padding:20px;line-height:1.5}
    .wrap{max-width:520px;margin:16px auto}
    .card{background:#131a2a;border:1px solid #26324d;border-radius:18px;padding:22px;box-shadow:0 12px 32px rgba(0,0,0,.35)}
    h1{margin:0 0 6px;font-size:22px;color:#fbbf24}
    .sub{margin:0 0 18px;color:#94a3b8;font-size:14px}
    .btn{display:block;width:100%;box-sizing:border-box;text-align:center;text-decoration:none;font-weight:700;padding:13px 16px;border-radius:12px;margin-bottom:10px;border:0;cursor:pointer;font-size:15px}
    .btn-dns{background:linear-gradient(135deg,#f59e0b,#d97706);color:#0b0f19}
    .btn-sr{background:#2563eb;color:#fff}
    .btn-dl{background:#1e293b;color:#e2e8f0;border:1px solid #334155}
    .box{background:#0b1120;border:1px solid #1e293b;border-radius:12px;padding:12px 14px;margin-top:14px;font-size:13px;color:#cbd5e1}
    code{word-break:break-all;color:#93c5fd;font-size:12px}
    ol{margin:8px 0 0;padding-left:18px}
    li{margin:4px 0}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>👑 KHON168 Gateway</h1>
      <p class="sub">Tải nhanh Hồ sơ DNS chống thu hồi &amp; Module Shadowrocket.</p>
      <a class="btn btn-dns" href="/Khon_AntiRevoke.mobileconfig">🛡️ Tải DNS Chống Thu Hồi (.mobileconfig)</a>
      <a class="btn btn-sr" href="${srInstall}">🚀 Thêm nhanh vào Shadowrocket</a>
      <a class="btn btn-dl" href="/khon.module?download=1">⬇️ Tải file khon.module</a>
      <button class="btn btn-dl" onclick="navigator.clipboard.writeText('${rawModule}').then(()=>this.textContent='✅ Đã sao chép link Module')">📋 Sao chép link khon.module</button>
      <div class="box">
        <strong>Link Module:</strong><br>
        <code>${rawModule}</code>
      </div>
      <div class="box">
        <strong>Hướng dẫn nhanh trên iPhone (dùng Safari):</strong>
        <ol>
          <li>Bấm <b>Tải DNS Chống Thu Hồi</b> → chọn <b>Cho phép</b>.</li>
          <li>Vào <b>Cài đặt → Đã tải về hồ sơ → Cài đặt</b>.</li>
          <li>Thêm <code>khon.module</code> vào Shadowrocket và bật <b>HTTPS Decryption</b>.</li>
          <li>Khi cần cập nhật config mới: tạm tắt DNS (chọn Tự động), bật VPN mở Locket rồi bật lại DNS.</li>
        </ol>
      </div>
    </div>
  </div>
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

    if ((path.startsWith("/images/") || path.startsWith("/pb-result/")) && (request.method === "GET" || request.method === "HEAD")) {
      const prefix = path.startsWith("/images/") ? "/images/" : "/pb-result/";
      const filename = path.slice(prefix.length);
      return handleGetImage(request, env, filename, ctx);
    }

    if (!verifyClientAuth(request, env)) {
      return jsonError(401, "unauthorized", "Token truy cập API Gateway không hợp lệ.");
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
