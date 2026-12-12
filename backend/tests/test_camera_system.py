"""Kiểm thử toàn diện 3 phân hệ Camera của KHON168.

Bao gồm:
1. Standard Camera: cấu hình ranh giới Backend/Frontend (flash, HDR, hẹn giờ, video, thư viện) và chuẩn hóa ảnh.
2. AI Camera / AI Filter: cấu hình provider qua biến môi trường (Cloudflare Workers AI, Gemini, auto fallback, safety block, custom prompt).
3. Unified Camera Pipeline & Catalog & Error handling.
"""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app as backend_app  # noqa: E402
from core import ai_providers, looks, net  # noqa: E402
from core.catalog import AI_PRESETS, CREATIVE_EFFECT_PRESETS  # noqa: E402
from core.filters import LOCAL_FILTERS, apply_local_filter, apply_pipeline  # noqa: E402
from core.session import SessionManager  # noqa: E402
from core.storage import FileImageStore  # noqa: E402


def _make_png(color: tuple[int, int, int] = (140, 180, 210), size: tuple[int, int] = (320, 400)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


SAMPLE_PNG = _make_png()


def _fake_validate(url: str, allowed_hosts, timeout: float = 3.0):
    if not url.startswith("https://cdn.locketcamera.com/"):
        raise net.DownloadError("unsafe_image_url", "URL test không hợp lệ.")
    return net.ValidatedUrl(url, "cdn.locketcamera.com", "/input.png", "", ("1.1.1.1",))


def _fake_download(validated: net.ValidatedUrl, *, max_bytes: int = 10 * 1024 * 1024, timeout: float = 8.0):
    return SAMPLE_PNG, "image/png"


class CameraSubsystemsTests(unittest.TestCase):
    """Kiểm thử 4 phân hệ Camera thông thường, DigiCam, AI Camera và Catalog."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.orig_store = backend_app.store
        self.orig_sessions = backend_app.sessions
        self.orig_worker_secret = backend_app.WORKER_SHARED_SECRET
        self.orig_hmac_secret = backend_app.VPS_HMAC_SECRET
        self.orig_access_token = backend_app.APP_ACCESS_TOKEN

        backend_app.store = FileImageStore(self.tmpdir.name, ttl_seconds=600)
        backend_app.sessions = SessionManager(ttl_seconds=600)
        backend_app._daily_usage.clear()
        backend_app._ai_times.clear()
        self.orig_ai_rate = backend_app.AI_RATE_LIMIT
        backend_app.AI_RATE_LIMIT = 50
        backend_app.WORKER_SHARED_SECRET = ""
        backend_app.VPS_HMAC_SECRET = ""
        backend_app.APP_ACCESS_TOKEN = ""

        self.client = TestClient(backend_app.app)
        self.p_val = patch.object(net, "validate_input_url", side_effect=_fake_validate)
        self.p_dl = patch.object(net, "download_image", side_effect=_fake_download)
        self.p_val.start()
        self.p_dl.start()

    def tearDown(self):
        self.p_val.stop()
        self.p_dl.stop()
        backend_app.store = self.orig_store
        backend_app.sessions = self.orig_sessions
        backend_app.AI_RATE_LIMIT = self.orig_ai_rate
        backend_app.WORKER_SHARED_SECRET = self.orig_worker_secret
        backend_app.VPS_HMAC_SECRET = self.orig_hmac_secret
        backend_app.APP_ACCESS_TOKEN = self.orig_access_token
        self.tmpdir.cleanup()

    def test_standard_camera_config_and_process(self):
        """Kiểm tra ranh giới Backend/Frontend cho Camera thông thường và chuẩn hóa ảnh."""
        cfg = self.client.get("/v1/camera/config")
        self.assertEqual(cfg.status_code, 200)
        data = cfg.json()
        self.assertEqual(data["project"], "KHON168")
        std = data["standardCamera"]
        self.assertTrue(std["photoNormalization"]["supportedOnBackend"])
        self.assertFalse(std["flash"]["supportedOnBackend"])
        self.assertTrue(std["flash"]["requiresFrontend"])
        self.assertFalse(std["hdr"]["supportedOnBackend"])
        self.assertTrue(std["hdr"]["requiresFrontend"])
        self.assertFalse(std["timer"]["supportedOnBackend"])
        self.assertFalse(std["video"]["supportedOnBackend"])
        self.assertTrue(std["gallery"]["supportedOnBackend"])
        self.assertTrue(std["gallery"]["requiresFrontend"])

        proc = self.client.post(
            "/v1/camera/process",
            json={"mode": "standard_camera", "imageUrl": "https://cdn.locketcamera.com/cam.png"},
        )
        self.assertEqual(proc.status_code, 200)
        self.assertEqual(proc.json()["processing"], "camera")
        self.assertEqual(proc.json()["mode"], "standard_camera")

    def test_unified_catalog(self):
        """Kiểm tra toàn bộ danh mục thống nhất của 3 phân hệ Camera."""
        cat = self.client.get("/v1/camera/catalog")
        self.assertEqual(cat.status_code, 200)
        body = cat.json()
        self.assertEqual(body["project"], "KHON168")
        self.assertNotIn("digicam", body)
        self.assertNotIn("digicam", body["modes"])
        self.assertEqual(body["aiCamera"]["count"], len(AI_PRESETS))
        self.assertGreaterEqual(body["photobooth"]["count"], 230)

    def test_ai_camera_providers_env_and_fallback(self):
        """Kiểm tra AI Camera chọn provider qua biến môi trường, fallback và xử lý lỗi."""
        ai_out = _make_png((250, 120, 160), (256, 256))

        # 1. Cấu hình Cloudflare Workers AI
        env_cf = {
            "AI_PROVIDER": "cloudflare",
            "CF_ACCOUNT_ID": "0123456789abcdef0123456789abcdef",
            "CF_API_TOKEN": "test_cf_token",
        }
        with patch.dict(os.environ, env_cf, clear=False), patch.object(
            ai_providers, "call_cloudflare_edit", return_value=(ai_out, "image/png")
        ) as m_cf:
            resp = self.client.post(
                "/v1/images/edit",
                json={"effectId": "ai_fireworks", "imageUrl": "https://cdn.locketcamera.com/a.png"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["processing"], "ai")
            self.assertEqual(resp.json()["provider"], "cloudflare")
            self.assertTrue(m_cf.called)

        # 2. Cấu hình Gemini Image API
        env_gem = {
            "AI_PROVIDER": "gemini",
            "GEMINI_API_KEY": "test_gem_key",
            "GEMINI_IMAGE_MODEL": "gemini-2.5-flash-image",
        }
        with patch.dict(os.environ, env_gem, clear=False), patch.object(
            ai_providers, "call_gemini_edit", return_value=(ai_out, "image/png")
        ) as m_gem:
            resp = self.client.post(
                "/generateFilteredImage",
                json={"data": {"filter_id": "ai_watercolor_art", "image_url": "https://cdn.locketcamera.com/a.png"}},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["processing"], "ai")
            self.assertTrue(resp.json()["provider"].startswith("gemini:"))
            self.assertTrue(m_gem.called)

        # 3. Auto mode: Cloudflare chạm quota (429) -> tự động fallback sang Gemini
        env_auto = {
            "AI_PROVIDER": "auto",
            "CF_ACCOUNT_ID": "0123456789abcdef0123456789abcdef",
            "CF_API_TOKEN": "test_cf_token",
            "GEMINI_API_KEY": "test_gem_key",
            "GEMINI_IMAGE_MODEL": "gemini-2.5-flash-image",
        }
        with patch.dict(os.environ, env_auto, clear=False), patch.object(
            ai_providers,
            "call_cloudflare_edit",
            side_effect=ai_providers.ProviderError("provider_rate_limited", "quota"),
        ), patch.object(
            ai_providers, "call_gemini_edit", return_value=(ai_out, "image/png")
        ):
            resp = self.client.post(
                "/v1/camera/process",
                json={
                    "mode": "ai_camera",
                    "prompt": "đeo kính râm",
                    "imageUrl": "https://cdn.locketcamera.com/a.png",
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.json()["provider"].startswith("gemini:"))

        # 4. Chặn an toàn (generation_blocked) -> trả 422 ngay, không fallback
        with patch.dict(os.environ, env_auto, clear=False), patch.object(
            ai_providers,
            "call_cloudflare_edit",
            side_effect=ai_providers.ProviderError("generation_blocked", "blocked"),
        ), patch.object(ai_providers, "call_gemini_edit") as m_gem_never:
            resp = self.client.post(
                "/v1/images/edit",
                json={"prompt": "test blocked", "imageUrl": "https://cdn.locketcamera.com/a.png"},
            )
            self.assertEqual(resp.status_code, 422)
            self.assertEqual(resp.json()["error"]["code"], "generation_blocked")
            m_gem_never.assert_not_called()

        # 5. Cấu hình VEXON AI API (https://api.vexonshop.shop)
        env_vexon = {
            "AI_PROVIDER": "vexon",
            "VEXON_API_KEY": "test_vexon_key",
            "VEXON_BASE_URL": "https://api.vexonshop.shop",
            "VEXON_IMAGE_MODEL": "gemini-2.5-flash-image",
        }
        with patch.dict(os.environ, env_vexon, clear=False), patch.object(
            ai_providers, "call_vexon_edit", return_value=(ai_out, "image/png")
        ) as m_vexon:
            resp = self.client.post(
                "/generateFilteredImage",
                json={"data": {"filter_id": "ai_fireworks", "image_url": "https://cdn.locketcamera.com/a.png"}},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["processing"], "ai")
            self.assertTrue(resp.json()["provider"].startswith("vexon:"))
            self.assertTrue(m_vexon.called)

    def test_custom_vietnamese_prompt_wrapper_and_errors(self):
        """Kiểm tra dịch prompt tiếng Việt và xử lý lỗi đầu vào của pipeline."""
        wrapped = looks.wrap_custom_prompt("đeo kính râm")
        self.assertIn("dark sunglasses", wrapped)
        self.assertIn("Keep the same person", wrapped)

        bad_mode = self.client.post(
            "/v1/camera/process",
            json={"mode": "unknown_mode", "imageUrl": "https://cdn.locketcamera.com/a.png"},
        )
        self.assertEqual(bad_mode.status_code, 400)
        self.assertEqual(bad_mode.json()["error"]["code"], "invalid_mode")

        removed_digicam = self.client.post(
            "/v1/camera/process",
            json={"mode": "digicam", "effectId": "digicam_ccd", "imageUrl": "https://cdn.locketcamera.com/a.png"},
        )
        self.assertEqual(removed_digicam.status_code, 400)
        self.assertEqual(removed_digicam.json()["error"]["code"], "invalid_mode")

    def test_creative_effects_and_effect_pipeline_across_modes(self):
        """Kiểm tra toàn bộ 21 hiệu ứng sáng tạo, điều chỉnh cường độ và tái sử dụng đa chế độ."""
        # 1. Chạy thực tế toàn bộ 21 hiệu ứng sáng tạo & lớp hậu kỳ
        for item in CREATIVE_EFFECT_PRESETS:
            eid = item["id"]
            self.assertIn(eid, LOCAL_FILTERS)
            out = apply_local_filter(SAMPLE_PNG, eid, intensity=0.8)
            self.assertGreater(len(out), 500, f"Hiệu ứng {eid} trả về ảnh rỗng")

        # 2. Intensity = 0.0 -> giữ nguyên pixel ảnh gốc; Pipeline kết hợp nhiều lớp
        zero_out = apply_local_filter(SAMPLE_PNG, "fx_cartoon", intensity=0.0)
        self.assertEqual(
            Image.open(io.BytesIO(zero_out)).size,
            Image.open(io.BytesIO(SAMPLE_PNG)).size,
        )
        stacked = apply_pipeline(
            SAMPLE_PNG,
            [
                {"id": "fx_golden_hour", "intensity": 0.9},
                {"id": "fx_light_leak", "intensity": 0.6},
                {"id": "fx_film_grain", "intensity": 0.4},
                {"id": "fx_vignette", "intensity": 0.5},
            ],
        )
        self.assertGreater(len(stacked), 500)

        # 3. Tái sử dụng Effect Pipeline trên Standard Camera và Photobooth
        r_std = self.client.post(
            "/v1/camera/process",
            json={
                "mode": "standard_camera",
                "imageUrl": "https://cdn.locketcamera.com/cam.png",
                "effects": [{"id": "fx_soft_blur", "intensity": 0.35}],
            },
        )
        self.assertEqual(r_std.status_code, 200)
        self.assertEqual(r_std.json()["appliedEffects"], 1)

        r_pb = self.client.post(
            "/v1/camera/process",
            json={
                "mode": "photobooth",
                "presetId": "pb_khung1_mona_lisa",
                "imageUrl": "https://cdn.locketcamera.com/cam.png",
                "effects": [{"id": "fx_sweet_hearts", "intensity": 0.6}],
            },
        )
        self.assertEqual(r_pb.status_code, 200)
        self.assertEqual(r_pb.json()["processing"], "photobooth")
        self.assertEqual(r_pb.json()["appliedEffects"], 1)

    def test_daily_device_quota_ai_and_photobooth(self):
        """Giới hạn 10 lượt AI & 10 lượt Photobooth/ngày/máy; chỉ trừ lượt khi thành công."""
        dev_a = "a" * 32
        dev_b = "b" * 32

        # 1. AI thất bại (503 ai_not_configured) không bị trừ lượt
        with patch.dict("os.environ", {"CF_ACCOUNT_ID": "", "CF_API_TOKEN": "", "GEMINI_API_KEY": "", "VEXON_API_KEY": ""}, clear=False):
            r_fail = self.client.post(
                f"/generateFilteredImage?d={dev_a}",
                json={"data": {"filter_id": "ai_golden_hour", "image_url": "https://cdn.locketcamera.com/cam.png"}},
            )
            self.assertEqual(r_fail.status_code, 503)

        # 2. AI thành công 10 lần trên máy A -> lần thứ 11 bị 429; máy B vẫn dùng được
        with patch("core.ai_providers.edit_image_with_ai", return_value=(SAMPLE_PNG, "gemini")):
            for i in range(10):
                r_ok = self.client.post(
                    f"/generateFilteredImage?d={dev_a}",
                    json={"data": {"filter_id": "ai_golden_hour", "image_url": "https://cdn.locketcamera.com/cam.png"}},
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertEqual(r_ok.json()["dailyRemaining"], 9 - i)

            r_limit = self.client.post(
                f"/generateFilteredImage?d={dev_a}",
                json={"data": {"filter_id": "ai_golden_hour", "image_url": "https://cdn.locketcamera.com/cam.png"}},
            )
            self.assertEqual(r_limit.status_code, 429)
            self.assertEqual(r_limit.json()["error"]["code"], "daily_limit_exceeded")

            r_other_dev = self.client.post(
                f"/generateFilteredImage?d={dev_b}",
                json={"data": {"filter_id": "ai_golden_hour", "image_url": "https://cdn.locketcamera.com/cam.png"}},
            )
            self.assertEqual(r_other_dev.status_code, 200)

        # 3. Photobooth 2 ảnh: shot 1/2 chưa trừ lượt; chỉ trừ 1 lượt khi hoàn tất 2/2; 10 lần -> lần 11 bị 429
        for i in range(10):
            cap = f"cap_quota_{i}"
            s1 = self.client.post(
                f"/generateFilteredImage?d={dev_a}",
                json={"data": {"filter_id": "pb_khung2_soulmate", "image_url": "https://cdn.locketcamera.com/cam.png"}},
                headers={"X-Khon-Capture-Id": cap, "X-Khon-Shot-Index": "1", "X-Khon-Request-Id": f"r1_{i}"},
            )
            self.assertEqual(s1.status_code, 200)
            self.assertFalse(s1.json()["result"]["khon_capture_complete"])

            s2 = self.client.post(
                f"/generateFilteredImage?d={dev_a}",
                json={"data": {"filter_id": "pb_khung2_soulmate", "image_url": "https://cdn.locketcamera.com/cam.png"}},
                headers={"X-Khon-Capture-Id": cap, "X-Khon-Shot-Index": "2", "X-Khon-Request-Id": f"r2_{i}"},
            )
            self.assertEqual(s2.status_code, 200)
            self.assertTrue(s2.json()["result"]["khon_capture_complete"])
            self.assertEqual(s2.json()["dailyRemaining"], 9 - i)

        r_pb_limit = self.client.post(
            f"/generateFilteredImage?d={dev_a}",
            json={"data": {"filter_id": "pb_khung1_mona_lisa", "image_url": "https://cdn.locketcamera.com/cam.png"}},
        )
        self.assertEqual(r_pb_limit.status_code, 429)
        self.assertEqual(r_pb_limit.json()["error"]["code"], "daily_limit_exceeded")

    def test_fortune_homework_and_studio_endpoints(self):
        """Kiểm tra Bói Toán cục bộ, Giải Bài Tập AI (mock) và Studio Test Lab."""
        # 1. Bói Toán cục bộ miễn phí
        r_ft = self.client.post(
            "/generateFilteredImage?d=fortune1111111111111111111111111",
            json={"data": {"filter_id": "fx_boi_tinh_duyen", "image_url": "https://cdn.locketcamera.com/cam.png"}},
        )
        self.assertEqual(r_ft.status_code, 200)
        self.assertEqual(r_ft.json()["mode"], "fortune")

        # 2. Giải Bài Tập AI (mock Gemini response)
        with patch.dict("os.environ", {"GEMINI_API_KEY": "fake_key"}, clear=False), patch(
            "core.fortune._ask_gemini_homework", return_value="Bước 1: x = 2\nĐáp án: 2"
        ):
            r_hw = self.client.post(
                "/generateFilteredImage?d=homework111111111111111111111111",
                json={"data": {"filter_id": "ai_giai_bai", "image_url": "https://cdn.locketcamera.com/cam.png"}},
            )
            self.assertEqual(r_hw.status_code, 200)
            self.assertEqual(r_hw.json()["mode"], "homework")

        # 3. Studio Test Lab (tắt khi chưa set STUDIO_ADMIN_TOKEN, bật khi có token)
        orig_studio = backend_app.STUDIO_ADMIN_TOKEN
        try:
            backend_app.STUDIO_ADMIN_TOKEN = ""
            self.assertEqual(self.client.get("/studio").status_code, 404)

            backend_app.STUDIO_ADMIN_TOKEN = "secret_studio_123"
            self.assertEqual(self.client.get("/studio").status_code, 200)
            self.assertEqual(self.client.get("/studio/api/summary").status_code, 401)
            r_sum = self.client.get("/studio/api/summary", headers={"X-Studio-Token": "secret_studio_123"})
            self.assertEqual(r_sum.status_code, 200)
            self.assertIn("fx_boi_toan", r_sum.json()["testPresets"])

            import base64

            r_test = self.client.post(
                "/studio/api/test",
                headers={"X-Studio-Token": "secret_studio_123"},
                json={"imageBase64": base64.b64encode(SAMPLE_PNG).decode("ascii"), "presetId": "fx_boi_toan"},
            )
            self.assertEqual(r_test.status_code, 200)
            self.assertTrue(r_test.json()["dataUrl"].startswith("data:image/png;base64,"))

            # Khung PNG nháp có lỗ trong suốt ở giữa
            draft_im = Image.new("RGBA", (600, 600), (255, 255, 255, 255))
            for x in range(100, 500):
                for y in range(100, 500):
                    draft_im.putpixel((x, y), (0, 0, 0, 0))
            draft_buf = io.BytesIO()
            draft_im.save(draft_buf, format="PNG")
            r_draft = self.client.post(
                "/studio/api/draft",
                headers={"X-Studio-Token": "secret_studio_123"},
                json={"frameBase64": base64.b64encode(draft_buf.getvalue()).decode("ascii"), "name": "pb_khung1_draft"},
            )
            self.assertEqual(r_draft.status_code, 200)
            self.assertEqual(r_draft.json()["slotCount"], 1)
        finally:
            backend_app.STUDIO_ADMIN_TOKEN = orig_studio


if __name__ == "__main__":
    unittest.main(verbosity=2)
