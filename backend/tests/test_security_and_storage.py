"""Kiểm thử bảo mật, SSRF, giới hạn upload, TTL & dọn dẹp dữ liệu cho KHON168 Backend."""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app as backend_app  # noqa: E402
from core import net  # noqa: E402
from core.r2_storage import R2ImageStore  # noqa: E402
from core.session import SessionManager  # noqa: E402
from core.storage import FileImageStore  # noqa: E402


def _make_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (100, 150, 200)).save(buf, format="PNG")
    return buf.getvalue()


class SecurityAndStorageTests(unittest.TestCase):
    """Kiểm thử SSRF, HMAC, rò rỉ API key, giới hạn upload và TTL storage."""

    def test_ssrf_url_and_ip_validation(self):
        """Chặn HTTP thường, port lạ, domain ngoài allowlist và IP nội bộ."""
        bad_urls = [
            "http://cdn.locketcamera.com/a.png",
            "https://cdn.locketcamera.com:8443/a.png",
            "https://user@cdn.locketcamera.com/a.png",
            "https://cdn.locketcamera.com/a.png#frag",
            "https://evil.example.com/a.png",
            "https://169.254.169.254/latest/meta-data/",
        ]
        for u in bad_urls:
            with self.assertRaises(net.DownloadError, msg=f"Phải chặn URL: {u}"):
                net.validate_input_url(u, net.DEFAULT_HOSTS)

        for private_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.10", "169.254.169.254", "::1", "0.0.0.0"):
            self.assertFalse(net.is_public_address(private_ip), f"Phải chặn IP nội bộ: {private_ip}")
        self.assertTrue(net.is_public_address("1.1.1.1"))

        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(net.DownloadError) as ctx:
                net.validate_input_url("https://cdn.locketcamera.com/a.png", net.DEFAULT_HOSTS)
            self.assertEqual(ctx.exception.code, "unsafe_image_host")

    def test_file_image_store_ttl_and_cleanup(self):
        """Kiểm tra TTL và tự động xóa ảnh hết hạn trên FileImageStore."""
        clock = [1000.0]
        with tempfile.TemporaryDirectory() as tmp:
            store = FileImageStore(tmp, ttl_seconds=60, now=lambda: clock[0])
            png = _make_png()
            name = store.save(png, "image/png")
            self.assertIsNotNone(store.read(name))

            # Chặn path traversal / tên file không hợp lệ
            self.assertIsNone(store.read("../secret.png"))
            self.assertIsNone(store.read("not_hex.png"))

            # Quá hạn TTL -> read trả về None và tự xóa file
            clock[0] = 1061.0
            self.assertIsNone(store.read(name))
            self.assertFalse((Path(tmp) / name).exists())

            # Kiểm tra cleanup() xóa file hết hạn và giữ lại file còn hạn
            f_old = store.save(png, "image/png")
            clock[0] = 1125.0
            f_new = store.save(png, "image/png")
            removed = store.cleanup()
            self.assertEqual(removed, 1)
            self.assertFalse((Path(tmp) / f_old).exists())
            self.assertTrue((Path(tmp) / f_new).exists())

    def test_r2_storage_ttl_and_cleanup_mocked(self):
        """Kiểm tra logic TTL metadata và dọn dẹp trên R2ImageStore (mock S3 client)."""
        clock = [2000.0]
        fake_client = MagicMock()
        r2 = R2ImageStore("test-bucket", "https://acct.r2.cloudflarestorage.com", ttl_seconds=120, now=lambda: clock[0], client=fake_client)
        png = _make_png()
        name = r2.save(png, "image/png")
        fake_client.put_object.assert_called_once()

        # Đọc khi còn hạn
        fake_body = MagicMock()
        fake_body.read.return_value = png
        fake_client.get_object.return_value = {
            "Body": fake_body,
            "Metadata": {"expires-at": "2120"},
            "ContentLength": len(png),
        }
        res = r2.read(name)
        self.assertIsNotNone(res)

        # Đọc khi hết hạn -> trả về None và gọi delete_object
        clock[0] = 2200.0
        fake_body2 = MagicMock()
        fake_client.get_object.return_value = {
            "Body": fake_body2,
            "Metadata": {"expires-at": "2120"},
            "ContentLength": len(png),
        }
        self.assertIsNone(r2.read(name))
        fake_client.delete_object.assert_called_with(Bucket="test-bucket", Key=f"generated/{name}")

        # cleanup() xóa object cũ hơn TTL
        old_dt = _dt.datetime.fromtimestamp(2000.0, tz=_dt.timezone.utc)
        paginator = MagicMock()
        paginator.paginate.return_value = [{"Contents": [{"Key": f"generated/{name}", "LastModified": old_dt}]}]
        fake_client.get_paginator.return_value = paginator
        self.assertEqual(r2.cleanup(), 1)

    def test_session_ttl_cleanup(self):
        """Kiểm tra SessionManager tự động dọn phiên hết hạn TTL."""
        clock = [500.0]
        sm = SessionManager(ttl_seconds=60, now=lambda: clock[0])
        s = sm.create("pb_khung2_soulmate", 2, capture_id="cap_ttl")
        self.assertIsNotNone(sm.get("cap_ttl"))
        clock[0] = 561.0
        self.assertIsNone(sm.get("cap_ttl"))

    def test_upload_limit_and_api_key_non_leakage_and_hmac_replay(self):
        """Kiểm tra giới hạn body 64KB, chống lộ secret và chống replay HMAC."""
        orig_w, orig_h = backend_app.WORKER_SHARED_SECRET, backend_app.VPS_HMAC_SECRET
        backend_app.WORKER_SHARED_SECRET = "super_secret_worker_key_123456"
        backend_app.VPS_HMAC_SECRET = "super_secret_hmac_key_12345678"
        try:
            client = TestClient(backend_app.app)
            env_secrets = {
                "CF_API_TOKEN": "cf_secret_should_never_leak",
                "GEMINI_API_KEY": "gem_secret_should_never_leak",
            }
            with patch.dict(os.environ, env_secrets, clear=False):
                h_resp = client.get("/health")
                self.assertEqual(h_resp.status_code, 200)
                h_text = h_resp.text
                for secret in ("cf_secret_should_never_leak", "gem_secret_should_never_leak", "super_secret_worker_key", "super_secret_hmac_key"):
                    self.assertNotIn(secret, h_text)

            # Body > 64KB -> 413 request_too_large
            big_body = b'{"mode":"standard_camera","pad":"' + b"a" * (65 * 1024) + b'"}'
            r_big = client.post("/v1/camera/process", content=big_body, headers={"Content-Type": "application/json"})
            self.assertEqual(r_big.status_code, 413)
            self.assertEqual(r_big.json()["error"]["code"], "request_too_large")

            # HMAC hết hạn (> 300s) -> 401 expired_signature
            raw = b'{"mode":"standard_camera","imageUrl":"https://cdn.locketcamera.com/a.png"}'
            old_ts = str(int(time.time()) - 400)
            msg = f"{old_ts}.POST./v1/camera/process.{hashlib.sha256(raw).hexdigest()}".encode()
            sig = hmac.new(backend_app.VPS_HMAC_SECRET.encode(), msg, hashlib.sha256).hexdigest()
            r_exp = client.post(
                "/v1/camera/process",
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-Worker-Secret": backend_app.WORKER_SHARED_SECRET,
                    "X-Khon-Timestamp": old_ts,
                    "X-Khon-Signature": sig,
                },
            )
            self.assertEqual(r_exp.status_code, 401)
            self.assertEqual(r_exp.json()["error"]["code"], "expired_signature")
        finally:
            backend_app.WORKER_SHARED_SECRET = orig_w
            backend_app.VPS_HMAC_SECRET = orig_h


if __name__ == "__main__":
    unittest.main(verbosity=2)
