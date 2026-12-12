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
