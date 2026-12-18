/**
 * Kiểm thử tích hợp cục bộ cho Cloudflare Worker API Gateway (worker/src/index.js).
 * Sử dụng Node built-in test runner + HTTP server thật trên 127.0.0.1 để kiểm tra:
 * - Xác thực client token (Bearer / X-Khon-Token)
 * - Ký HMAC-SHA256 + X-Worker-Secret gửi xuống VPS
 * - Chuyển tiếp đầy đủ header X-Chunn-*
 * - Viết lại outputUrl về domain Worker
 * - Giới hạn payload 64KB, timeout 504, lỗi JSON 502, kiểm tra tên file /images/ & R2 TTL
 */
import test from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import crypto from "node:crypto";
import worker from "../src/index.js";

function startMockVps(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(async (req, res) => {
      const chunks = [];
      for await (const c of req) chunks.push(c);
      const rawBody = Buffer.concat(chunks);
      await handler(req, res, rawBody);
    });
    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      resolve({ server, origin: `http://127.0.0.1:${addr.port}` });
    });
  });
}

test("Worker Gateway: auth, HMAC signing, X-Chunn headers và rewrite outputUrl", async () => {
  const sharedSecret = "worker_secret_test_1234567890";
  const hmacSecret = "hmac_secret_test_123456789012";
  const clientToken = "client_token_khon168";
  const fakeFilename = "a".repeat(48) + ".png";

  const { server, origin } = await startMockVps(async (req, res, rawBody) => {
    if (req.url === "/health") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ ok: true, service: "khon168-camera-backend" }));
      return;
    }

    // Xác minh Worker -> VPS secret & HMAC-SHA256
    assert.equal(req.headers["x-worker-secret"], sharedSecret);
    assert.equal(req.headers["x-chunn-request-id"], "req_w_1");
    assert.equal(req.headers["x-chunn-capture-id"], "cap_w_1");
    assert.equal(req.headers["x-chunn-shot-index"], "2");

    const ts = req.headers["x-khon-timestamp"];
    const sig = req.headers["x-khon-signature"];
    const bodyHash = crypto.createHash("sha256").update(rawBody).digest("hex");
    const payload = `${ts}.${req.method}.${req.url}.${bodyHash}`;
    const expectedSig = crypto.createHmac("sha256", hmacSecret).update(payload).digest("hex");
    assert.equal(sig, expectedSig);

    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(
      JSON.stringify({
        result: { status: 200, imageUrl: `${origin}/images/${fakeFilename}`, chunn_capture_complete: true },
        outputUrl: `${origin}/images/${fakeFilename}`,
        filename: fakeFilename,
      })
    );
  });

  const env = {
    VPS_ORIGIN: origin,
    APP_ACCESS_TOKEN: clientToken,
    WORKER_SHARED_SECRET: sharedSecret,
    VPS_HMAC_SECRET: hmacSecret,
  };

  try {
    // 1. /health công khai
    const hRes = await worker.fetch(new Request("https://gw.khon168.test/health"), env);
    assert.equal(hRes.status, 200);
    assert.equal((await hRes.json()).ok, true);

    // 2. Thiếu token -> 401
    const unauth = await worker.fetch(
      new Request("https://gw.khon168.test/v1/camera/process", { method: "POST", body: "{}" }),
      env
    );
    assert.equal(unauth.status, 401);

    // 3. Hợp lệ -> chuyển tiếp + rewrite outputUrl về gw.khon168.test
    const okRes = await worker.fetch(
      new Request("https://gw.khon168.test/generateFilteredImage", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${clientToken}`,
          "X-Chunn-Request-Id": "req_w_1",
          "X-Chunn-Capture-Id": "cap_w_1",
          "X-Chunn-Shot-Index": "2",
        },
        body: JSON.stringify({ data: { filter_id: "pb_khung2_soulmate", image_url: "https://cdn.locketcamera.com/a.png" } }),
      }),
      env
    );
    assert.equal(okRes.status, 200);
    const body = await okRes.json();
    assert.equal(body.outputUrl, `https://gw.khon168.test/images/${fakeFilename}`);
    assert.equal(body.result.imageUrl, `https://gw.khon168.test/images/${fakeFilename}`);

    // 4. Payload > 64KB -> 413
    const big = await worker.fetch(
      new Request("https://gw.khon168.test/v1/camera/process", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Khon-Token": clientToken },
        body: JSON.stringify({ pad: "x".repeat(65 * 1024) }),
      }),
      env
    );
    assert.equal(big.status, 413);
  } finally {
    server.close();
  }
});

test("Worker Gateway: timeout 504, invalid JSON 502 và R2 TTL /images/", async () => {
  const { server, origin } = await startMockVps(async (req, res) => {
    if (req.url === "/v1/camera/config") {
      // Giả lập treo vượt quá VPS_TIMEOUT_MS
      setTimeout(() => {
        if (!res.writableEnded) {
          res.writeHead(200);
          res.end("{}");
        }
      }, 2500);
      return;
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end("not-valid-json{{{");
  });

  const validName = "b".repeat(48) + ".png";
  const expiredName = "c".repeat(48) + ".png";
  const deletedKeys = [];
  const mockR2 = {
    async get(key) {
      if (key === `generated/${validName}`) {
        return {
          body: new Uint8Array([137, 80, 78, 71]),
          size: 4,
          httpMetadata: { contentType: "image/png" },
          customMetadata: { "expires-at": String(Math.floor(Date.now() / 1000) + 300) },
        };
      }
      if (key === `generated/${expiredName}`) {
        return {
          body: new Uint8Array([1, 2, 3]),
          size: 3,
          httpMetadata: { contentType: "image/png" },
          customMetadata: { "expires-at": "1000" },
        };
      }
      return null;
    },
    async delete(key) {
      deletedKeys.push(key);
    },
  };

  const env = {
    VPS_ORIGIN: origin,
    APP_ACCESS_TOKEN: "tok",
    VPS_TIMEOUT_MS: "1000",
    IMAGES_BUCKET: mockR2,
  };

  try {
    const tOut = await worker.fetch(
      new Request("https://gw.khon168.test/v1/camera/config", { headers: { Authorization: "Bearer tok" } }),
      env
    );
    assert.equal(tOut.status, 504);
    assert.equal((await tOut.json()).error.code, "vps_timeout");

    const badJson = await worker.fetch(
      new Request("https://gw.khon168.test/v1/presets", { headers: { Authorization: "Bearer tok" } }),
      env
    );
    assert.equal(badJson.status, 502);
    assert.equal((await badJson.json()).error.code, "invalid_vps_response");

    const traversalImg = await worker.fetch(new Request("https://gw.khon168.test/images/../../etc/passwd"), env);
    assert.equal(traversalImg.status, 401);

    const badImg = await worker.fetch(new Request("https://gw.khon168.test/images/not_a_valid_48hex.png"), env);
    assert.equal(badImg.status, 400);

    const expImg = await worker.fetch(new Request(`https://gw.khon168.test/images/${expiredName}`), env);
    assert.equal(expImg.status, 404);
    assert.deepEqual(deletedKeys, [`generated/${expiredName}`]);

    const okImg = await worker.fetch(new Request(`https://gw.khon168.test/images/${validName}`), env);
    assert.equal(okImg.status, 200);

    const pbResultImg = await worker.fetch(new Request(`https://gw.khon168.test/pb-result/${validName}`), env);
    assert.equal(pbResultImg.status, 200);
  } finally {
    server.close();
  }
});

function buildDnsQueryPacket(domain) {
  const parts = domain.split(".");
  const qname = [];
  for (const p of parts) {
    qname.push(p.length, ...Buffer.from(p, "ascii"));
  }
  qname.push(0);
  const header = Buffer.from([0x12, 0x34, 0x01, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00]);
  const qtypeQclass = Buffer.from([0x00, 0x01, 0x00, 0x01]);
  return Buffer.concat([header, Buffer.from(qname), qtypeQclass]);
}

test("Worker Gateway: Portal HTML, tải Khon_AntiRevoke.mobileconfig và DoH chặn 4 domain", async () => {
  const env = { APP_ACCESS_TOKEN: "secret-should-not-block-portal" };

  const portalRes = await worker.fetch(new Request("https://gateway.khonahihi.workers.dev/"), env);
  assert.equal(portalRes.status, 200);
  assert.match(portalRes.headers.get("Content-Type"), /text\/html/);
  const html = await portalRes.text();
  assert.match(html, /\/Khon_AntiRevoke\.mobileconfig/);
  assert.match(html, /khon\.module/);

  const dnsPortalRes = await worker.fetch(new Request("https://gateway.khonahihi.workers.dev/dns-query"), env);
  assert.equal(dnsPortalRes.status, 200);
  assert.match(dnsPortalRes.headers.get("Content-Type"), /text\/html/);

  const cfgRes = await worker.fetch(new Request("https://gateway.khonahihi.workers.dev/Khon_AntiRevoke.mobileconfig"), env);
  assert.equal(cfgRes.status, 200);
  assert.equal(cfgRes.headers.get("Content-Type"), "application/x-apple-aspen-config");
  const xml = await cfgRes.text();
  assert.match(xml, /https:\/\/gateway\.khonahihi\.workers\.dev\/dns-query/);
  assert.match(xml, /api\.revenuecat\.com/);

  const dnsWire = buildDnsQueryPacket("api.revenuecat.com");
  const dohRes = await worker.fetch(
    new Request("https://gateway.khonahihi.workers.dev/dns-query", {
      method: "POST",
      headers: { "Content-Type": "application/dns-message" },
      body: dnsWire,
    }),
    env
  );
  assert.equal(dohRes.status, 200);
  assert.equal(dohRes.headers.get("Content-Type"), "application/dns-message");
  const outBuf = new Uint8Array(await dohRes.arrayBuffer());
  assert.equal(outBuf[0], 0x12);
  assert.equal(outBuf[1], 0x34);
  assert.equal(outBuf[3] & 0x0f, 3); // NXDOMAIN

  const capJson = await worker.fetch(
    new Request("https://gateway.khonahihi.workers.dev/generateCaption", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Khon-Token": env.APP_ACCESS_TOKEN },
      body: JSON.stringify({ data: { style: "quote" } }),
    }),
    env
  );
  assert.equal(capJson.status, 200);
  assert.match(capJson.headers.get("Content-Type"), /application\/json/);
  assert.ok((await capJson.json()).result.caption.length > 0);

  const capSse = await worker.fetch(
    new Request("https://gateway.khonahihi.workers.dev/generateCaption", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
        "X-Khon-Token": env.APP_ACCESS_TOKEN,
      },
      body: JSON.stringify({
        data: {
          style: "breaking_news",
          response_format: { json_schema: { schema: { type: "object", properties: { headline: { type: "string" }, category: { type: "string" } } } } },
        },
      }),
    }),
    env
  );
  assert.equal(capSse.status, 200);
  assert.match(capSse.headers.get("Content-Type"), /text\/event-stream/);
  const sseText = await capSse.text();
  assert.match(sseText, /"result":\{"status":200,"caption":/);

  const capGet = await worker.fetch(
    new Request("https://gateway.khonahihi.workers.dev/generateCaption?style=quote", {
      method: "GET",
      headers: { "X-Khon-Token": env.APP_ACCESS_TOKEN },
    }),
    env
  );
  assert.equal(capGet.status, 200);
  assert.ok((await capGet.json()).result.caption.length > 0);

  const capQuoteSchema = await worker.fetch(
    new Request("https://gateway.khonahihi.workers.dev/generateCaption", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Khon-Token": env.APP_ACCESS_TOKEN },
      body: JSON.stringify({
        data: {
          style: "quote",
          response_format: {
            json_schema: {
              schema: {
                type: "object",
                properties: {
                  quote: { type: ["string", "null"] },
                  author: { anyOf: [{ type: "string" }, { type: "null" }] },
                },
              },
            },
          },
        },
      }),
    }),
    env
  );
  assert.equal(capQuoteSchema.status, 200);
  const quoteJson = await capQuoteSchema.json();
  const parsedInner = JSON.parse(quoteJson.result.caption);
  assert.ok(typeof parsedInner.quote === "string" && parsedInner.quote.length > 0);
  assert.ok(typeof parsedInner.author === "string" && parsedInner.author.length > 0);

  const dbgRes = await worker.fetch(new Request("https://gateway.khonahihi.workers.dev/debug/caption-shape"), env);
  assert.equal(dbgRes.status, 200);
  const dbgJson = await dbgRes.json();
  assert.equal(dbgJson.lastCaptionShape.hasSchema, true);
  assert.deepEqual(dbgJson.lastCaptionShape.schemaTree, { quote: "string", author: "string" });

  // Case thực tế Locket iOS: { data: { analytics, model, image_base64, prompt } } không có response_format
  const capLocketQuote = await worker.fetch(
    new Request("https://gateway.khonahihi.workers.dev/generateCaption", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Khon-Token": env.APP_ACCESS_TOKEN },
      body: JSON.stringify({
        data: {
          analytics: { feature: "quote" },
          model: "gemini-flash",
          image_base64: "breaking_news_false_positive_in_base64_headline",
          prompt: "Generate a short quote with author for this photo",
        },
      }),
    }),
    env
  );
  assert.equal(capLocketQuote.status, 200);
  const locketQuoteJson = await capLocketQuote.json();
  assert.ok(typeof locketQuoteJson.result.data.quote === "string" && locketQuoteJson.result.data.quote.length > 0);
  assert.ok(typeof locketQuoteJson.result.data.author === "string" && locketQuoteJson.result.data.author.length > 0);
  const dbgRes2 = await worker.fetch(new Request("https://gateway.khonahihi.workers.dev/debug/caption-shape"), env);
  const dbgJson2 = await dbgRes2.json();
  assert.equal(dbgJson2.lastCaptionShape.isNews, false);

  // /usage & /v1/usage phải yêu cầu đăng nhập bằng USAGE_PASSWORD
  const { server: usageSrv, origin: usageOrigin } = await startMockVps(async (req, res) => {
    if (req.url.startsWith("/v1/usage")) {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(
        JSON.stringify({
          ok: true,
          date: "2026-12-18",
          limits: { ai: 3, photobooth: 10 },
          totals: { ai: 1, photobooth: 0, devices: 1 },
          devices: [{ deviceKey: "locket:@khon", aiUsed: 1, aiLimit: 3, photoboothUsed: 0, presets: { ai_cr7_portugal: 1 } }],
        })
      );
      return;
    }
    res.writeHead(404);
    res.end("{}");
  });
  const usageEnv = { ...env, USAGE_PASSWORD: "my-usage-secret", VPS_ORIGIN: usageOrigin };
  try {
    const unauthUsage = await worker.fetch(new Request("https://gateway.khonahihi.workers.dev/usage"), usageEnv);
    assert.equal(unauthUsage.status, 200);
    assert.match(await unauthUsage.text(), /Thống Kê Riêng Tư/);

    const badUsageLogin = await worker.fetch(
      new Request("https://gateway.khonahihi.workers.dev/usage/login", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: "password=wrong",
      }),
      usageEnv
    );
    assert.equal(badUsageLogin.status, 401);

    const okUsageLogin = await worker.fetch(
      new Request("https://gateway.khonahihi.workers.dev/usage/login", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: "password=my-usage-secret",
      }),
      usageEnv
    );
    assert.equal(okUsageLogin.status, 303);
    const usageCookie = (okUsageLogin.headers.get("Set-Cookie") || "").split(";")[0];
    assert.match(usageCookie, /khon_usage=/);

    const authUsagePage = await worker.fetch(
      new Request("https://gateway.khonahihi.workers.dev/usage", { headers: { Cookie: usageCookie } }),
      usageEnv
    );
    assert.equal(authUsagePage.status, 200);
    const usageHtml = await authUsagePage.text();
    assert.match(usageHtml, /locket:@khon/);
    assert.match(usageHtml, /ai_cr7_portugal/);

    const authUsageJson = await worker.fetch(
      new Request("https://gateway.khonahihi.workers.dev/v1/usage", { headers: { Cookie: usageCookie } }),
      usageEnv
    );
    assert.equal(authUsageJson.status, 200);
  } finally {
    usageSrv.close();
  }
});
