/**
 * KHON168 API Gateway — Cloudflare Worker
 *
 * Vai trò:
 * 1. Xác thực yêu cầu từ client/Shadowrocket (APP_ACCESS_TOKEN).
 * 2. Kiểm tra hợp lệ cơ bản, giới hạn kích thước body và điều phối tới VPS xử lý ảnh.
 * 3. Ký xác thực Worker-to-VPS bằng X-Worker-Secret + HMAC-SHA256 (chống replay attack).
 * 4. Viết lại outputUrl về domain của Worker Gateway để ẩn hoàn toàn IP/domain VPS.
 * 5. (Tùy chọn) Đọc ảnh tạm /images/{name} trực tiếp từ Cloudflare R2 nếu có binding IMAGES_BUCKET.
 */

const MAX_BODY_BYTES = 64 * 1024;
const SAFE_IMAGE_NAME = /^[a-f0-9]{48}\.(?:png|jpg|webp)$/;

/**
 * So sánh chuỗi theo thời gian hằng (constant-time) để chống timing attack.
 */
function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const enc = new TextEncoder();
  const bufA = enc.encode(a);
  const bufB = enc.encode(b);
  if (bufA.length !== bufB.length) return false;
  let diff = 0;
  for (let i = 0; i < bufA.length; i++) {
    diff |= bufA[i] ^ bufB[i];
  }
  return diff === 0;
}

/**
 * Tính mã băm SHA-256 dạng hex chữ thường.
 */
async function sha256Hex(buffer) {
  const hash = await crypto.subtle.digest("SHA-256", buffer);
  return [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

/**
 * Tạo chữ ký HMAC-SHA256 cho request từ Worker gửi tới VPS.
 */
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

/**
 * Trả về phản hồi JSON lỗi chuẩn kèm header bảo mật.
 */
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

/**
 * Xác thực token của client gửi lên API Gateway.
 */
function verifyClientAuth(request, env) {
  const expectedToken = (env.APP_ACCESS_TOKEN || "").trim();
  if (!expectedToken) return true;

  const authHeader = request.headers.get("Authorization") || "";
  const customHeader = request.headers.get("X-Khon-Token") || "";
  if (authHeader.startsWith("Bearer ")) {
    return timingSafeEqual(authHeader.slice(7).trim(), expectedToken);
  }
  if (customHeader) {
    return timingSafeEqual(customHeader.trim(), expectedToken);
  }
  return false;
}

/**
 * Chuyển tiếp request đã xác thực từ Worker sang VPS kèm chữ ký bảo mật.
 */
async function forwardToVps(request, env, pathWithQuery, bodyBuffer) {
  const vpsOrigin = (env.VPS_ORIGIN || "").trim().replace(/\/+$/, "");
  if (!vpsOrigin) {
    return jsonError(503, "gateway_not_configured", "Chưa cấu hình VPS_ORIGIN trên Worker.");
  }

  const targetUrl = `${vpsOrigin}${pathWithQuery}`;
  const pathOnly = pathWithQuery.split("?")[0];
  const headers = new Headers();

  const contentType = request.headers.get("Content-Type");
  if (contentType) headers.set("Content-Type", contentType);
  const forwardHeaders = [
    "Authorization",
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
  if (respType.includes("application/json")) {
    let data;
    try {
      data = await vpsResponse.json();
    } catch {
      return jsonError(502, "invalid_vps_response", "Phản hồi JSON từ VPS không hợp lệ.");
    }
    const gatewayOrigin = new URL(request.url).origin;

    // Viết lại URL ảnh trả về để client luôn đi qua Worker Gateway
    if (data && typeof data.filename === "string") {
      const publicImageUrl = `${gatewayOrigin}/images/${data.filename}`;
      data.outputUrl = publicImageUrl;
      if (data.result && typeof data.result === "object") {
        data.result.imageUrl = publicImageUrl;
        data.result.outputUrl = publicImageUrl;
      }
    }

    return new Response(JSON.stringify(data), {
      status: vpsResponse.status,
      headers: {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Access-Control-Allow-Origin": "*",
      },
    });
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

/**
 * Phục vụ ảnh tạm /images/{name}: ưu tiên đọc trực tiếp từ R2 nếu có binding, ngược lại proxy qua VPS.
 */
async function handleGetImage(request, env, filename) {
  if (!SAFE_IMAGE_NAME.test(filename)) {
    return jsonError(400, "invalid_image_name", "Tên file ảnh không hợp lệ.");
  }

  if (env.IMAGES_BUCKET) {
    const key = `generated/${filename}`;
    const obj = await env.IMAGES_BUCKET.get(key);
    if (!obj) {
      return jsonError(404, "image_not_found", "Ảnh không tồn tại hoặc đã hết hạn.");
    }
    const expiresAt = Number(obj.customMetadata?.["expires-at"] || "0");
    if (expiresAt > 0 && expiresAt <= Math.floor(Date.now() / 1000)) {
      await env.IMAGES_BUCKET.delete(key);
      return jsonError(404, "image_expired", "Ảnh tạm đã hết hạn TTL.");
    }
    return new Response(request.method === "HEAD" ? null : obj.body, {
      status: 200,
      headers: {
        "Content-Type": obj.httpMetadata?.contentType || "image/png",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Length": String(obj.size),
      },
    });
  }

  return forwardToVps(request, env, `/images/${filename}`, null);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname;

    // Hỗ trợ CORS preflight
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": "*",
          "Access-Control-Allow-Methods": "GET, POST, HEAD, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Khon-Token, X-Chunn-Request-Id, X-Chunn-Capture-Id, X-Chunn-Shot-Index, X-Chunn-Filter-Id, X-Chunn-Prompt",
          "Access-Control-Max-Age": "86400",
        },
      });
    }

    // 1. Health check công khai của Gateway + kiểm tra kết nối VPS
    if (path === "/health" && request.method === "GET") {
      return forwardToVps(request, env, "/health", null);
    }

    // 2. Truy xuất ảnh kết quả tạm qua capability URL (48-hex)
    if (path.startsWith("/images/") && (request.method === "GET" || request.method === "HEAD")) {
      const filename = path.slice("/images/".length);
      return handleGetImage(request, env, filename);
    }

    // 3. Các endpoint API còn lại bắt buộc xác thực client token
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
    const isAllowed =
      allowedRoutes.includes(path) || path.startsWith("/v1/sessions/");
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

    return forwardToVps(request, env, `${path}${url.search}`, bodyBuffer);
  },
};
