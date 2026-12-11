"""Kiểm thử End-to-End (HTTP thật qua Uvicorn), Load Test tăng dần và kiểm tra AI thật (nếu có key).

Phân biệt rõ:
- Test E2E & Load Test cục bộ: chạy server Uvicorn thật trên 127.0.0.1, ký HMAC chuẩn Worker,
  chỉ mock phần tải ảnh nguồn từ Internet để không phụ thuộc mạng ngoài.
- Test AI thật (Cloudflare Workers AI / Gemini): CHỈ chạy khi biến môi trường có key thật;
  nếu thiếu key sẽ skip rõ ràng, tuyệt đối không dùng mock để kết luận API thật đã chạy.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import io
import json
import os
import socket
import statistics
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import uvicorn
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app as backend_app  # noqa: E402
from core import ai_providers, net  # noqa: E402
from core.session import SessionManager  # noqa: E402
from core.storage import FileImageStore  # noqa: E402


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (320, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


SAMPLE_BYTES = _make_png((120, 170, 220))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fake_validate(url: str, allowed_hosts, timeout: float = 3.0):
    return net.ValidatedUrl(url, "cdn.locketcamera.com", "/s.png", "", ("1.1.1.1",))


def _fake_download(validated: net.ValidatedUrl, *, max_bytes: int = 10 * 1024 * 1024, timeout: float = 8.0):
    return SAMPLE_BYTES, "image/png"


class E2EAndLoadTests(unittest.TestCase):
    """Kiểm thử E2E qua HTTP thật và chịu tải tăng dần (5 -> 15 -> 30 luồng đồng thời)."""

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.TemporaryDirectory()
        cls.orig_store = backend_app.store
        cls.orig_sessions = backend_app.sessions
        cls.orig_w = backend_app.WORKER_SHARED_SECRET
        cls.orig_h = backend_app.VPS_HMAC_SECRET
        cls.orig_rate = backend_app.LOCAL_RATE_LIMIT
        cls.orig_conc = backend_app.MAX_CONCURRENT

        backend_app.store = FileImageStore(cls.tmpdir.name, ttl_seconds=600)
        backend_app.sessions = SessionManager(ttl_seconds=600)
        backend_app.WORKER_SHARED_SECRET = "e2e_worker_secret_1234567890"
        backend_app.VPS_HMAC_SECRET = "e2e_hmac_secret_123456789012"
        backend_app.LOCAL_RATE_LIMIT = 1500
        backend_app.MAX_CONCURRENT = 8

        cls.p_val = patch.object(net, "validate_input_url", side_effect=_fake_validate)
        cls.p_dl = patch.object(net, "download_image", side_effect=_fake_download)
        cls.p_val.start()
        cls.p_dl.start()

        cls.port = _free_port()
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        config = uvicorn.Config(backend_app.app, host="127.0.0.1", port=cls.port, log_level="warning")
        cls.server = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()

        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                r = httpx.get(f"{cls.base_url}/health", timeout=1.0)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.server.should_exit = True
        cls.thread.join(timeout=5)
        cls.p_val.stop()
        cls.p_dl.stop()
        backend_app.store = cls.orig_store
        backend_app.sessions = cls.orig_sessions
        backend_app.WORKER_SHARED_SECRET = cls.orig_w
        backend_app.VPS_HMAC_SECRET = cls.orig_h
        backend_app.LOCAL_RATE_LIMIT = cls.orig_rate
        backend_app.MAX_CONCURRENT = cls.orig_conc
        backend_app._local_times.clear()
        backend_app._ai_times.clear()
        cls.tmpdir.cleanup()

    def _signed_post(self, client: httpx.Client, path: str, payload: dict, extra_headers: dict | None = None):
        raw = json.dumps(payload).encode("utf-8")
        ts = str(int(time.time()))
        msg = f"{ts}.POST.{path}.{hashlib.sha256(raw).hexdigest()}".encode("utf-8")
        sig = hmac.new(backend_app.VPS_HMAC_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()
        headers = {
            "Content-Type": "application/json",
            "X-Worker-Secret": backend_app.WORKER_SHARED_SECRET,
            "X-Khon-Timestamp": ts,
            "X-Khon-Signature": sig,
        }
        if extra_headers:
            headers.update(extra_headers)
        return client.post(f"{self.base_url}{path}", content=raw, headers=headers, timeout=15.0)

    def test_e2e_http_photobooth_digicam_and_standard_camera(self):
        """E2E qua HTTP socket thật: Standard Camera -> DigiCam -> Photobooth 2 ảnh -> tải PNG."""
        with httpx.Client() as client:
            # 1. Standard Camera
            r_std = self._signed_post(
                client,
                "/v1/camera/process",
                {"mode": "standard_camera", "imageUrl": "https://cdn.locketcamera.com/1.png"},
            )
            self.assertEqual(r_std.status_code, 200)
            self.assertEqual(r_std.json()["processing"], "camera")

            # 2. DigiCam
            r_dg = self._signed_post(
                client,
                "/v1/camera/process",
                {"mode": "digicam", "effectId": "digicam_ccd", "imageUrl": "https://cdn.locketcamera.com/1.png"},
            )
            self.assertEqual(r_dg.status_code, 200)
            self.assertEqual(r_dg.json()["processing"], "filter")

            # 3. Photobooth 2 ảnh (including weekday_depth 1-shot check)
            r_wd = self._signed_post(
                client,
                "/generateFilteredImage",
                {"data": {"filter_id": "weekday_depth", "prompt": "weekday_depth", "image_url": "https://cdn.locketcamera.com/1.png"}},
            )
            self.assertEqual(r_wd.status_code, 200)
            self.assertEqual(r_wd.json()["processing"], "photobooth")

            cap_id = "e2e_cap_2"
            s1 = self._signed_post(
                client,
                "/generateFilteredImage",
                {"data": {"filter_id": "pb_khung2_soulmate", "image_url": "https://cdn.locketcamera.com/1.png"}},
                {"X-Chunn-Request-Id": "e2e_1", "X-Chunn-Capture-Id": cap_id, "X-Chunn-Shot-Index": "1"},
            )
            self.assertEqual(s1.status_code, 200)
            self.assertFalse(s1.json()["result"]["chunn_capture_complete"])

            s2 = self._signed_post(
                client,
                "/generateFilteredImage",
                {"data": {"filter_id": "pb_khung2_soulmate", "image_url": "https://cdn.locketcamera.com/2.png"}},
                {"X-Chunn-Request-Id": "e2e_2", "X-Chunn-Capture-Id": cap_id, "X-Chunn-Shot-Index": "2"},
            )
            self.assertEqual(s2.status_code, 200)
            self.assertTrue(s2.json()["result"]["chunn_capture_complete"])
            fname = s2.json()["filename"]
            img = client.get(f"{self.base_url}/images/{fname}", timeout=5.0)
            self.assertEqual(img.status_code, 200)
            self.assertTrue(img.content.startswith(b"\x89PNG"))

    def test_gradual_load_5_15_30_concurrent_users(self):
        """Load test tăng dần 5 -> 15 -> 30 người dùng đồng thời trên DigiCam & Photobooth."""
        for workers in (5, 15, 30):
            latencies: list[float] = []

            def one_user(idx: int) -> int:
                t0 = time.perf_counter()
                with httpx.Client() as client:
                    r = self._signed_post(
                        client,
                        "/v1/camera/process",
                        {
                            "mode": "digicam",
                            "effectId": "digicam_polaroid",
                            "imageUrl": "https://cdn.locketcamera.com/load.png",
                        },
                    )
                latencies.append((time.perf_counter() - t0) * 1000.0)
                return r.status_code

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                statuses = list(pool.map(one_user, range(workers)))

            ok_count = sum(1 for s in statuses if s == 200)
            p50 = statistics.median(latencies)
            p95 = sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)]
            print(f"\n[LOAD {workers} concurrent] ok={ok_count}/{workers} p50={p50:.1f}ms p95={p95:.1f}ms")
            self.assertEqual(ok_count, workers, f"Có request lỗi ở mức {workers} concurrent: {statuses}")


class RealExternalAITests(unittest.TestCase):
    """Kiểm thử API thật tới Cloudflare Workers AI / Gemini (chỉ chạy khi có key thật trong env)."""

    @unittest.skipUnless(
        os.getenv("CF_ACCOUNT_ID") and os.getenv("CF_API_TOKEN"),
        "Bỏ qua test thật Cloudflare Workers AI vì chưa cấu hình CF_ACCOUNT_ID / CF_API_TOKEN.",
    )
    def test_real_cloudflare_workers_ai(self):
        out, prov = ai_providers.edit_image_with_ai(
            (SAMPLE_BYTES, "image/png"),
            "Add soft warm sunlight",
            preferred_provider="cloudflare",
            deadline_seconds=45.0,
        )
        self.assertEqual(prov, "cloudflare")
        self.assertTrue(out.startswith(b"\x89PNG"))

    @unittest.skipUnless(
        os.getenv("GEMINI_API_KEY"),
        "Bỏ qua test thật Gemini API vì chưa cấu hình GEMINI_API_KEY.",
    )
    def test_real_gemini_image_api(self):
        out, prov = ai_providers.edit_image_with_ai(
            (SAMPLE_BYTES, "image/png"),
            "Add soft warm sunlight",
            preferred_provider="gemini",
            deadline_seconds=45.0,
        )
        self.assertTrue(prov.startswith("gemini:"))
        self.assertTrue(out.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
