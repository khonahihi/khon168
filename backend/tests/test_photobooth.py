"""Bộ kiểm thử cục bộ toàn diện cho KHON168 Photobooth Backend.

Kiểm tra:
1. Chụp 1 ảnh (single-shot) và nhiều ảnh (2, 3, 4-shot) qua /generateFilteredImage theo chuẩn Chunn.
2. Xử lý request trùng (cùng X-Chunn-Request-Id) và retry an toàn (khác requestId nhưng cùng shotIndex + imageUrl).
3. Kiểm soát xung đột & sai thứ tự (shot_conflict, invalid_shot_order, invalid_shot_index, preset_mismatch, capture_already_complete).
4. Nhiều phiên chụp đồng thời (concurrent sessions) không lẫn trạng thái.
5. API /v1/sessions, /v1/images/compose, /v1/images/filter và xác thực HMAC Worker-to-VPS.
6. Kiểm tra toàn bộ 241 template thực tế trong thư mục images/ (ID, slotCount, overlay, composition).
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app as backend_app  # noqa: E402
from core import net  # noqa: E402
from core.composition import (  # noqa: E402
    DEFAULT_TEMPLATE_DIR,
    _load_preset,
    compose_images,
    infer_slot_count,
)
from core.session import SessionManager  # noqa: E402
from core.storage import FileImageStore  # noqa: E402


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (400, 500)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


SAMPLE_IMAGES = {
    "https://cdn.locketcamera.com/shot1.png": (_make_png((220, 90, 90)), "image/png"),
    "https://cdn.locketcamera.com/shot2.png": (_make_png((90, 200, 110)), "image/png"),
    "https://cdn.locketcamera.com/shot3.png": (_make_png((90, 130, 230)), "image/png"),
    "https://cdn.locketcamera.com/shot4.png": (_make_png((230, 190, 80)), "image/png"),
}


def _fake_validate(url: str, allowed_hosts, timeout: float = 3.0):
    if url not in SAMPLE_IMAGES:
        raise net.DownloadError("unsafe_image_url", "URL không nằm trong dữ liệu test.")
    return net.ValidatedUrl(url, "cdn.locketcamera.com", "/shot.png", "", ("1.1.1.1",))


def _fake_download(validated: net.ValidatedUrl, *, max_bytes: int = 10 * 1024 * 1024, timeout: float = 8.0):
    return SAMPLE_IMAGES[validated.url]


class PhotoboothBackendTests(unittest.TestCase):
    """Kiểm thử API Photobooth, session, retry, idempotency và composition."""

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
        backend_app.WORKER_SHARED_SECRET = self.orig_worker_secret
        backend_app.VPS_HMAC_SECRET = self.orig_hmac_secret
        backend_app.APP_ACCESS_TOKEN = self.orig_access_token
        self.tmpdir.cleanup()

    def _chunn_post(self, *, filter_id: str, capture_id: str, shot_index: int, request_id: str, image_url: str):
        return self.client.post(
            "/generateFilteredImage",
            headers={
                "Content-Type": "application/json",
                "X-Chunn-Request-Id": request_id,
                "X-Chunn-Capture-Id": capture_id,
                "X-Chunn-Shot-Index": str(shot_index),
                "X-Chunn-Filter-Id": filter_id,
            },
            json={"data": {"filter_id": filter_id, "image_url": image_url}},
        )

    def test_single_shot_capture_chunn(self):
        """Chụp 1 ảnh hoàn tất ngay và trả về đúng metadata Chunn."""
        resp = self._chunn_post(
            filter_id="pb_khung1_mona_lisa",
            capture_id="cap_single_01",
            shot_index=1,
            request_id="req_single_1",
            image_url="https://cdn.locketcamera.com/shot1.png",
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        res = body["result"]
        self.assertEqual(res["status"], 200)
        self.assertEqual(res["chunn_capture_id"], "cap_single_01")
        self.assertEqual(res["chunn_shot_index"], 1)
        self.assertEqual(res["chunn_total_shots"], 1)
        self.assertTrue(res["chunn_capture_complete"])
        self.assertIn("filename", body)

        img_resp = self.client.get(f"/images/{body['filename']}")
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp.headers["content-type"], "image/png")

        # Kiểm tra alias /pb-result/{filename} và header X-Khon-*
        pb_resp = self.client.get(f"/pb-result/{body['filename']}")
        self.assertEqual(pb_resp.status_code, 200)
        khon_req = self.client.post(
            "/generateFilteredImage",
            headers={
                "Content-Type": "application/json",
                "X-Khon-Request-Id": "req_khon_1",
                "X-Khon-Capture-Id": "cap_khon_1",
                "X-Khon-Shot-Index": "1",
                "X-Khon-Filter-Id": "pb_khung1_mona_lisa",
            },
            json={"data": {"filter_id": "pb_khung1_mona_lisa", "image_url": "https://cdn.locketcamera.com/shot1.png"}},
        )
        self.assertEqual(khon_req.status_code, 200)
        self.assertEqual(khon_req.json()["result"]["khon_capture_id"], "cap_khon_1")
        self.assertTrue(khon_req.json()["result"]["khon_capture_complete"])

    def test_multi_shot_capture_2_3_4_slots(self):
        """Chụp tuần tự 2, 3 và 4 ảnh cho các template tương ứng."""
        cases = [
            ("pb_khung2_soulmate", 2),
            ("pb_khung3_photo_iphone", 3),
            ("pb_khung4_scrapbook_do", 4),
        ]
        urls = list(SAMPLE_IMAGES.keys())
        for preset_id, total in cases:
            cap_id = f"cap_multi_{total}"
            for idx in range(1, total + 1):
                resp = self._chunn_post(
                    filter_id=preset_id,
                    capture_id=cap_id,
                    shot_index=idx,
                    request_id=f"req_{total}_{idx}",
                    image_url=urls[idx - 1],
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                res = resp.json()["result"]
                self.assertEqual(res["chunn_capture_id"], cap_id)
                self.assertEqual(res["chunn_shot_index"], idx)
                self.assertEqual(res["chunn_total_shots"], total)
                if idx < total:
                    self.assertFalse(res["chunn_capture_complete"])
                    slot_file = backend_app.DEFAULT_TEMPLATE_DIR / f"slot {idx}-{total}.png"
                    if slot_file.is_file():
                        fname = resp.json()["filename"]
                        img_resp = self.client.get(f"/images/{fname}")
                        self.assertEqual(img_resp.status_code, 200)
                        self.assertEqual(img_resp.content, slot_file.read_bytes())
                else:
                    self.assertTrue(res["chunn_capture_complete"])
                    fname = resp.json()["filename"]
                    self.assertEqual(self.client.get(f"/images/{fname}").status_code, 200)

    def test_duplicate_request_and_safe_retry(self):
        """Trùng X-Chunn-Request-Id hoặc retry cùng (shotIndex, imageUrl) phải idempotent."""
        cap_id = "cap_retry_01"
        url1 = "https://cdn.locketcamera.com/shot1.png"
        url2 = "https://cdn.locketcamera.com/shot2.png"

        # Tấm 1
        r1 = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=1,
            request_id="req_r_1",
            image_url=url1,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertFalse(r1.json()["result"]["chunn_capture_complete"])

        # Gửi lại đúng requestId (duplicate)
        r1_dup = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=1,
            request_id="req_r_1",
            image_url=url1,
        )
        self.assertEqual(r1_dup.status_code, 200)
        self.assertTrue(r1_dup.json().get("idempotentReplay"))

        # Retry tấm 1 với requestId mới nhưng cùng ảnh
        r1_retry = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=1,
            request_id="req_r_1_new",
            image_url=url1,
        )
        self.assertEqual(r1_retry.status_code, 200)
        self.assertTrue(r1_retry.json().get("idempotentReplay"))

        # Tấm 2 (hoàn tất)
        r2 = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=2,
            request_id="req_r_2",
            image_url=url2,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertTrue(r2.json()["result"]["chunn_capture_complete"])
        fname = r2.json()["filename"]

        # Retry tấm 2 sau khi đã hoàn tất -> trả lại đúng filename cũ
        r2_retry = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=2,
            request_id="req_r_2_retry",
            image_url=url2,
        )
        self.assertEqual(r2_retry.status_code, 200)
        self.assertEqual(r2_retry.json()["filename"], fname)
        self.assertTrue(r2_retry.json()["result"]["chunn_capture_complete"])

    def test_out_of_order_and_conflict_errors(self):
        """Từ chối sai thứ tự, xung đột ảnh, đổi preset giữa chừng và gửi dư shot."""
        cap_id = "cap_err_01"
        url1 = "https://cdn.locketcamera.com/shot1.png"
        url2 = "https://cdn.locketcamera.com/shot2.png"

        # Gửi shotIndex=2 khi chưa có shotIndex=1 -> 409 invalid_shot_order
        bad_order = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=2,
            request_id="req_bad_1",
            image_url=url2,
        )
        self.assertEqual(bad_order.status_code, 409)
        self.assertEqual(bad_order.json()["error"]["code"], "invalid_shot_order")

        # Gửi shotIndex=1 hợp lệ
        ok1 = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=1,
            request_id="req_ok_1",
            image_url=url1,
        )
        self.assertEqual(ok1.status_code, 200)

        # Gửi lại shotIndex=1 nhưng khác ảnh -> 409 shot_conflict
        conflict = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=1,
            request_id="req_conflict_1",
            image_url=url2,
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error"]["code"], "shot_conflict")

        # Đổi presetId giữa chừng -> 409 preset_mismatch
        mismatch = self._chunn_post(
            filter_id="pb_khung2_anhco",
            capture_id=cap_id,
            shot_index=2,
            request_id="req_mismatch",
            image_url=url2,
        )
        self.assertEqual(mismatch.status_code, 409)
        self.assertEqual(mismatch.json()["error"]["code"], "preset_mismatch")

        # Hoàn tất shotIndex=2
        ok2 = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=2,
            request_id="req_ok_2",
            image_url=url2,
        )
        self.assertEqual(ok2.status_code, 200)

        # Gửi dư shotIndex=3 -> 409 capture_already_complete
        extra = self._chunn_post(
            filter_id="pb_khung2_soulmate",
            capture_id=cap_id,
            shot_index=3,
            request_id="req_extra",
            image_url=url1,
        )
        self.assertEqual(extra.status_code, 409)
        self.assertEqual(extra.json()["error"]["code"], "capture_already_complete")

    def test_concurrent_sessions_isolation(self):
        """Nhiều phiên chụp chạy song song không bị lẫn ảnh hay trạng thái."""
        urls = list(SAMPLE_IMAGES.keys())

        def run_session(idx: int):
            cap_id = f"cap_concurrent_{idx}"
            preset = "pb_khung2_soulmate"
            r1 = self._chunn_post(
                filter_id=preset,
                capture_id=cap_id,
                shot_index=1,
                request_id=f"c_{idx}_1",
                image_url=urls[0],
            )
            r2 = self._chunn_post(
                filter_id=preset,
                capture_id=cap_id,
                shot_index=2,
                request_id=f"c_{idx}_2",
                image_url=urls[1],
            )
            return r1.status_code, r2.status_code, r2.json()["result"]["chunn_capture_complete"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(run_session, range(8)))

        for s1, s2, done in results:
            self.assertEqual(s1, 200)
            self.assertEqual(s2, 200)
            self.assertTrue(done)

    def test_v1_sessions_and_compose_and_ai_disabled(self):
        """Kiểm tra đồng bộ các API /v1/sessions, /v1/images/compose và chặn AI."""
        # 1. /v1/sessions
        s_resp = self.client.post("/v1/sessions", json={"presetId": "pb_khung2_soulmate"})
        self.assertEqual(s_resp.status_code, 200)
        sid = s_resp.json()["sessionId"]

        sh1 = self.client.post(f"/v1/sessions/{sid}/shots", json={"imageUrl": "https://cdn.locketcamera.com/shot1.png"})
        self.assertEqual(sh1.status_code, 200)
        self.assertEqual(sh1.json()["status"], "collecting")

        sh2 = self.client.post(f"/v1/sessions/{sid}/shots", json={"imageUrl": "https://cdn.locketcamera.com/shot2.png"})
        self.assertEqual(sh2.status_code, 200)
        self.assertEqual(sh2.json()["status"], "completed")

        # 2. /v1/images/compose
        c_resp = self.client.post(
            "/v1/images/compose",
            json={
                "presetId": "pb_khung3_photo_iphone",
                "imageUrls": [
                    "https://cdn.locketcamera.com/shot1.png",
                    "https://cdn.locketcamera.com/shot2.png",
                    "https://cdn.locketcamera.com/shot3.png",
                ],
            },
        )
        self.assertEqual(c_resp.status_code, 200)
        self.assertEqual(c_resp.json()["slotCount"], 3)

        # 3. AI Filter khi chưa cấu hình provider -> 503 ai_not_configured
        ai_resp = self.client.post(
            "/generateFilteredImage",
            json={"data": {"filter_id": "ai_fireworks", "image_url": "https://cdn.locketcamera.com/shot1.png"}},
        )
        self.assertEqual(ai_resp.status_code, 503)
        self.assertEqual(ai_resp.json()["error"]["code"], "ai_not_configured")

    def test_worker_hmac_security(self):
        """Kiểm tra xác thực HMAC-SHA256 + X-Worker-Secret giữa Cloudflare Worker và VPS."""
        backend_app.WORKER_SHARED_SECRET = "test_worker_secret_32_chars_long"
        backend_app.VPS_HMAC_SECRET = "test_hmac_secret_32_chars_long__"

        payload = {"presetId": "pb_khung1_mona_lisa", "imageUrl": "https://cdn.locketcamera.com/shot1.png"}
        raw = json.dumps(payload).encode("utf-8")

        # Thiếu header bảo mật -> 401
        unauth = self.client.post("/v1/images/compose", content=raw, headers={"Content-Type": "application/json"})
        self.assertEqual(unauth.status_code, 401)

        # Đủ secret + chữ ký HMAC hợp lệ -> 200
        ts = str(int(time.time()))
        body_hash = hashlib.sha256(raw).hexdigest()
        msg = f"{ts}.POST./v1/images/compose.{body_hash}".encode("utf-8")
        sig = hmac.new(backend_app.VPS_HMAC_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()

        ok = self.client.post(
            "/v1/images/compose",
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-Worker-Secret": backend_app.WORKER_SHARED_SECRET,
                "X-Khon-Timestamp": ts,
                "X-Khon-Signature": sig,
            },
        )
        self.assertEqual(ok.status_code, 200)

    def test_booth_param_multi_shot_without_headers_and_new_round(self):
        """Luồng 307 Redirect (?d=boothId, không header X-Khon-Shot-Index) cho 2/3/4 ảnh và chụp lượt mới."""
        booth = "c" * 32
        for preset_id, slots in [
            ("pb_khung2_soulmate", 2),
            ("pb_khung3_photo_iphone", 3),
            ("pb_khung4_4cut", 4),
        ]:
            for round_idx in range(2):
                for s in range(1, slots + 1):
                    r = self.client.post(
                        f"/generateFilteredImage?d={booth}",
                        json={
                            "data": {
                                "filter_id": preset_id,
                                "image_url": f"https://cdn.locketcamera.com/shot{s}.png",
                            }
                        },
                    )
                    self.assertEqual(r.status_code, 200, f"{preset_id} round={round_idx} shot={s}: {r.text}")
                    res = r.json()["result"]
                    self.assertEqual(res["khon_shot_index"], s)
                    self.assertEqual(res["khon_total_shots"], slots)
                    self.assertEqual(res["khon_capture_complete"], s == slots)
                    img_resp = self.client.get(res["outputUrl"].replace("http://testserver", ""))
                    self.assertEqual(img_resp.status_code, 200)


class AllTemplatesAuditTests(unittest.TestCase):
    """Kiểm tra toàn bộ template thực tế trong thư mục images/ của KHON168."""

    def test_all_photobooth_templates_load_and_compose_consistent_slots(self):
        """Mọi template pb_khung*, cmt_*, trend_*, weekday_depth đều nạp đúng số slot và ghép ảnh thành công."""
        tpl_files = sorted(
            p for p in DEFAULT_TEMPLATE_DIR.glob("*.png")
            if p.stem.startswith(("pb_khung", "cmt_", "trend_")) or p.stem == "weekday_depth"
        )
        self.assertGreaterEqual(len(tpl_files), 242, "Phải có đầy đủ 242 template Photobooth trong images/.")

        sample = (_make_png((180, 140, 210), (300, 300)), "image/png")
        for tpl in tpl_files:
            pid = tpl.stem
            expected_slots = infer_slot_count(pid)
            preset = _load_preset(pid)
            self.assertEqual(len(preset.slots), expected_slots, f"Sai số slot ở template {pid}")

            out, mime, meta = compose_images([sample] * expected_slots, pid)
            self.assertEqual(mime, "image/png", f"Sai định dạng xuất ở {pid}")
            self.assertEqual(meta["slotCount"], expected_slots, f"Sai meta slotCount ở {pid}")
            self.assertGreater(len(out), 1000, f"Ảnh xuất rỗng ở {pid}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
