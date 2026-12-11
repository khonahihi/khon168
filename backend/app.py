"""KHON168 Photobooth Backend — FastAPI service chạy trên VPS.

Đảm nhiệm xử lý ảnh cục bộ (Pillow + OpenCV + YuNet):
- Ghép ảnh Photobooth / Khung viền 1..4 ô từ thư mục ``images/`` của KHON168.
- Áp dụng bộ lọc màu cục bộ (Camera Filters).
- Quản lý phiên chụp nhiều tấm (Photobooth Session) có TTL.
- Lưu ảnh kết quả tạm thời trên ổ đĩa VPS (``FileImageStore``) hoặc Cloudflare R2 (``R2ImageStore``).
- Chưa triển khai AI Filter ở giai đoạn này.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from core import filters, net
from core.composition import (
    DEFAULT_TEMPLATE_DIR,
    CompositionError,
    compose_images,
    validate_composition_request,
)
from core.session import SessionManager
from core.storage import FileImageStore, image_type

MIB = 1024 * 1024


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(lo, min(hi, val))


# ------------------------------------------------------------------ Cấu hình môi trường
APP_ACCESS_TOKEN = os.getenv("APP_ACCESS_TOKEN", "").strip()
WORKER_SHARED_SECRET = os.getenv("WORKER_SHARED_SECRET", "").strip()
VPS_HMAC_SECRET = os.getenv("VPS_HMAC_SECRET", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
ALLOWED_HOSTS = (
    tuple(
        h.strip().lower()
        for h in os.getenv("INPUT_IMAGE_HOSTS", ",".join(net.DEFAULT_HOSTS)).split(",")
        if h.strip()
    )
    or net.DEFAULT_HOSTS
)

IMAGE_STORE_MODE = os.getenv("IMAGE_STORE", "file").strip().lower()
DATA_DIR = os.getenv("DATA_DIR", "/tmp/khon168-generated")
IMAGE_TTL = _int_env("IMAGE_TTL_SECONDS", 900, 60, 86400)
SESSION_TTL = _int_env("SESSION_TTL_SECONDS", 900, 60, 86400)

LOCAL_RATE_LIMIT = _int_env("LOCAL_RATE_LIMIT_PER_MINUTE", 60, 1, 2000)
MAX_CONCURRENT = _int_env("MAX_CONCURRENT", 4, 1, 16)
COMPOSE_QUEUE_SIZE = _int_env("COMPOSE_QUEUE_SIZE", 100, 1, 500)
COMPOSE_QUEUE_SECONDS = _int_env("COMPOSE_QUEUE_SECONDS", 10, 1, 30)
DOWNLOAD_TIMEOUT = _int_env("DOWNLOAD_TIMEOUT_MS", 8000, 1000, 20000) / 1000
MAX_BODY_BYTES = 64 * 1024
MAX_IMAGE_BYTES = 10 * MIB
HMAC_SKEW_SECONDS = 300

if IMAGE_STORE_MODE == "r2":
    from core.r2_storage import R2ImageStore

    store = R2ImageStore.from_env(IMAGE_TTL)
else:
    store = FileImageStore(DATA_DIR, IMAGE_TTL)

sessions = SessionManager(ttl_seconds=SESSION_TTL)

_state_lock = threading.Lock()
_local_times: deque[float] = deque()
_in_flight = 0
_last_cleanup = 0.0
_compose_waiters: deque[object] = deque()

log = logging.getLogger("khon168")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("KHON168 %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False


class ApiError(Exception):
    """Lỗi API chuẩn trả về JSON thống nhất cho Worker và client."""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message


def _maybe_cleanup() -> None:
    global _last_cleanup
    now = time.monotonic()
    if now - _last_cleanup >= 60:
        _last_cleanup = now
        try:
            store.cleanup()
        except Exception:
            pass
        try:
            sessions.cleanup()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Tạo vòng lặp nền dọn dẹp ảnh và phiên hết hạn mỗi 60 giây."""
    async def clean_expired():
        while True:
            await run_in_threadpool(_maybe_cleanup)
            await asyncio.sleep(60)

    task = asyncio.create_task(clean_expired())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        store.close()


app = FastAPI(
    title="KHON168 Photobooth Backend",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


def _err(status: int, code: str, message: str):
    if status >= 400:
        log.info("error status=%s code=%s", status, code)
    return JSONResponse(
        {"error": {"code": code, "message": message}},
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


def _origin(request: Request) -> str:
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL
    proto = request.headers.get("x-forwarded-proto", request.url.scheme or "https").split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    host = host.split(",")[0].strip()
    return f"{proto}://{host}"


def _verify_worker_or_token(request: Request, raw_body: bytes = b"") -> None:
    """Xác thực request đến từ Cloudflare Worker (HMAC + Shared Secret) hoặc Bearer Token."""
    if WORKER_SHARED_SECRET:
        provided_secret = request.headers.get("x-worker-secret", "")
        if not hmac.compare_digest(provided_secret, WORKER_SHARED_SECRET):
            raise ApiError(401, "unauthorized_gateway", "Thiếu hoặc sai X-Worker-Secret.")

    if VPS_HMAC_SECRET:
        ts_str = request.headers.get("x-khon-timestamp", "").strip()
        sig = request.headers.get("x-khon-signature", "").strip().lower()
        if not ts_str.isdigit() or not sig:
            raise ApiError(401, "invalid_signature", "Thiếu chữ ký HMAC từ API Gateway.")
        ts = int(ts_str)
        if abs(time.time() - ts) > HMAC_SKEW_SECONDS:
            raise ApiError(401, "expired_signature", "Chữ ký HMAC đã hết hạn.")
        body_hash = hashlib.sha256(raw_body).hexdigest()
        payload = f"{ts_str}.{request.method.upper()}.{request.url.path}.{body_hash}".encode("utf-8")
        expected_sig = hmac.new(VPS_HMAC_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            raise ApiError(401, "invalid_signature", "Chữ ký HMAC không hợp lệ.")

    # Nếu chưa bật lớp bảo vệ Worker (ví dụ chạy local), kiểm tra APP_ACCESS_TOKEN nếu có
    if not WORKER_SHARED_SECRET and not VPS_HMAC_SECRET and APP_ACCESS_TOKEN:
        header = request.headers.get("authorization", "")
        if not hmac.compare_digest(header, "Bearer " + APP_ACCESS_TOKEN):
            raise ApiError(401, "unauthorized", "Thiếu hoặc sai Bearer token.")


async def _read_raw_and_json(request: Request, limit: int = MAX_BODY_BYTES) -> tuple[bytes, dict]:
    """Đọc toàn bộ body (giới hạn dung lượng) để vừa kiểm tra HMAC vừa parse JSON."""
    ctype = request.headers.get("content-type", "")
    if not re.match(r"application/json(?:\s*;|$)", ctype, re.I):
        raise ApiError(415, "invalid_content_type", "Yêu cầu Content-Type: application/json.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise ApiError(413, "request_too_large", "Dữ liệu gửi lên vượt quá giới hạn.")
        raw.extend(chunk)
    raw_bytes = bytes(raw)
    _verify_worker_or_token(request, raw_bytes)
    try:
        body = json.loads(raw_bytes)
    except Exception:
        raise ApiError(400, "invalid_json", "Body phải là JSON hợp lệ.")
    if not isinstance(body, dict):
        raise ApiError(400, "invalid_input", "Body phải là một JSON object.")
    return raw_bytes, body


def _rate_gate() -> None:
    global _in_flight
    with _state_lock:
        if _in_flight >= MAX_CONCURRENT:
            raise ApiError(429, "backend_busy", "Hệ thống đang xử lý ảnh khác, vui lòng thử lại.")
        now = time.monotonic()
        while _local_times and now - _local_times[0] >= 60:
            _local_times.popleft()
        if len(_local_times) >= LOCAL_RATE_LIMIT:
            raise ApiError(429, "backend_rate_limited", "Vượt quá giới hạn số lượt xử lý mỗi phút.")
        _local_times.append(now)
        _in_flight += 1


async def _admit_compose() -> None:
    """Hàng đợi FIFO nhẹ cho tác vụ ghép ảnh để không làm nghẽn worker thread."""
    if len(_compose_waiters) >= COMPOSE_QUEUE_SIZE:
        raise ApiError(429, "queue_full", "Hàng đợi ghép ảnh đang đầy.")
    ticket = object()
    _compose_waiters.append(ticket)
    deadline = time.monotonic() + COMPOSE_QUEUE_SECONDS
    try:
        while time.monotonic() < deadline:
            if _compose_waiters[0] is ticket:
                try:
                    _rate_gate()
                    return
                except ApiError as exc:
                    if exc.code != "backend_busy":
                        raise
            await asyncio.sleep(0.025)
        raise ApiError(429, "queue_timeout", "Hết thời gian chờ trong hàng đợi ghép ảnh.")
    finally:
        _compose_waiters.remove(ticket)


def _release() -> None:
    global _in_flight
    with _state_lock:
        _in_flight = max(0, _in_flight - 1)


def _url_error(value, exc: net.DownloadError) -> ApiError:
    try:
        from urllib.parse import urlsplit

        host = (urlsplit(value).hostname or "?") if isinstance(value, str) else type(value).__name__
    except Exception:
        host = "?"
    log.info("image_url_rejected code=%s host=%s", exc.code, host[:80])
    return ApiError(502 if exc.code == "image_download_failed" else 400, exc.code, str(exc))


def _download_sources(source_urls: list[str]) -> list[tuple[bytes, str]]:
    """Tải và kiểm tra các ảnh nguồn theo danh sách URL (tái sử dụng nếu trùng URL trong cùng request)."""
    images: list[tuple[bytes, str]] = []
    downloaded: dict[str, tuple[bytes, str]] = {}
    for url_str in source_urls:
        if url_str not in downloaded:
            try:
                validated = net.validate_input_url(
                    url_str, ALLOWED_HOSTS, timeout=min(3.0, DOWNLOAD_TIMEOUT)
                )
                data, mime = net.download_image(
                    validated, max_bytes=MAX_IMAGE_BYTES, timeout=DOWNLOAD_TIMEOUT
                )
            except net.DownloadError as exc:
                raise _url_error(url_str, exc)
            if image_type(data) != mime:
                raise ApiError(415, "invalid_image", "Ảnh đầu vào không đúng định dạng hỗ trợ.")
            downloaded[url_str] = (data, mime)
        images.append(downloaded[url_str])
    return images


def _do_compose(source_urls: list[str], preset_id: str) -> tuple[bytes, dict]:
    images = _download_sources(source_urls)
    try:
        generated, mime, meta = compose_images(images, preset_id)
    except CompositionError as exc:
        raise ApiError(exc.status, exc.code, exc.message)
    if mime != "image/png":
        raise ApiError(502, "invalid_generated_image", "Định dạng ảnh sau khi ghép không hợp lệ.")
    return generated, meta


def _do_filter(image_url: str, effect_id: str) -> bytes:
    images = _download_sources([image_url])
    try:
        return filters.apply_local_filter(images[0][0], effect_id)
    except filters.FilterError as exc:
        raise ApiError(400, "filter_failed", str(exc))


# ------------------------------------------------------------------ Routes
@app.get("/health")
async def health():
    """Health check cho Docker, VPS và Cloudflare Worker."""
    tpl_count = len(list(DEFAULT_TEMPLATE_DIR.glob("*.png"))) if DEFAULT_TEMPLATE_DIR.is_dir() else 0
    return JSONResponse(
        {
            "ok": True,
            "service": "khon168-photobooth-backend",
            "storageMode": IMAGE_STORE_MODE,
            "imageTtlSeconds": IMAGE_TTL,
            "templateCount": tpl_count,
            "localFiltersCount": len(filters.LOCAL_FILTERS),
            "aiFilterEnabled": False,
            "workerAuthEnabled": bool(WORKER_SHARED_SECRET or VPS_HMAC_SECRET),
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v1/presets")
async def list_presets(request: Request):
    """Liệt kê các template Photobooth/Frame hiện có trong thư mục images/."""
    try:
        _verify_worker_or_token(request)
        if not DEFAULT_TEMPLATE_DIR.is_dir():
            return JSONResponse({"count": 0, "presets": []}, headers={"Cache-Control": "no-store"})
        items = []
        for p in sorted(DEFAULT_TEMPLATE_DIR.glob("*.png")):
            pid = p.stem
            if pid.startswith(("pb_khung", "cmt_")):
                items.append({"id": pid, "file": p.name})
        return JSONResponse({"count": len(items), "presets": items}, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.api_route("/images/{name}", methods=["GET", "HEAD"])
async def get_image(name: str, request: Request):
    """Phục vụ ảnh kết quả tạm thời trước khi hết hạn TTL."""
    trace = hashlib.sha256(name.encode()).hexdigest()[:16]
    await run_in_threadpool(_maybe_cleanup)
    try:
        result = await run_in_threadpool(store.read, name)
    except Exception:
        return _err(503, "storage_unavailable", "Kho lưu trữ ảnh tạm thời không khả dụng.")
    if result is None:
        log.info("result_missing trace=%s", trace)
        return _err(404, "image_not_found", "Ảnh không tồn tại hoặc đã hết hạn TTL.")
    data, mime = result
    log.info("result_read trace=%s method=%s bytes=%d", trace, request.method, len(data))
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Length": str(len(data)),
    }
    return Response(b"" if request.method == "HEAD" else data, media_type=mime, headers=headers)


@app.post("/v1/images/compose")
async def images_compose(request: Request):
    """Ghép 1..4 ảnh theo presetId Photobooth/Frame và trả về outputUrl tạm."""
    arrival = time.monotonic()
    try:
        _, body = await _read_raw_and_json(request)
        preset_id = body.get("presetId")
        if (
            not isinstance(preset_id, str)
            or not preset_id
            or len(preset_id) > 100
            or ("imageUrl" in body) == ("imageUrls" in body)
        ):
            raise ApiError(400, "invalid_input", "Cần truyền presetId cùng imageUrl hoặc imageUrls.")
        source_urls = [body["imageUrl"]] if "imageUrl" in body else body["imageUrls"]
        if (
            not isinstance(source_urls, list)
            or len(source_urls) not in (1, 2, 3, 4)
            or any(not isinstance(u, str) or not u or len(u) > 4096 for u in source_urls)
        ):
            raise ApiError(400, "invalid_input", "Cần truyền từ 1 đến 4 URL ảnh hợp lệ.")

        try:
            validate_composition_request(preset_id, len(source_urls))
        except CompositionError as exc:
            raise ApiError(exc.status, exc.code, exc.message)

        await _admit_compose()
        started = time.monotonic()
        try:
            out, meta = await run_in_threadpool(_do_compose, source_urls, preset_id)
            filename = await run_in_threadpool(store.save, out, "image/png")
        finally:
            _release()

        trace = hashlib.sha256(filename.encode()).hexdigest()[:16]
        log.info(
            "compose_ready trace=%s preset=%s slots=%d wait_ms=%d work_ms=%d bytes=%d",
            trace,
            preset_id,
            len(source_urls),
            (started - arrival) * 1000,
            (time.monotonic() - started) * 1000,
            len(out),
        )
        return JSONResponse(
            {
                "outputUrl": f"{_origin(request)}/images/{filename}",
                "filename": filename,
                "expiresInSeconds": IMAGE_TTL,
                "sourceImageCount": meta["sourceImageCount"],
                "slotCount": meta["slotCount"],
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Xử lý ghép ảnh gặp sự cố.")


@app.post("/v1/images/filter")
async def images_filter(request: Request):
    """Áp dụng bộ lọc màu cục bộ (Camera Filters) lên 1 ảnh."""
    try:
        _, body = await _read_raw_and_json(request)
        effect_id = body.get("effectId")
        image_url = body.get("imageUrl")
        if (
            not isinstance(effect_id, str)
            or effect_id not in filters.LOCAL_FILTERS
            or not isinstance(image_url, str)
            or not image_url
            or len(image_url) > 4096
        ):
            raise ApiError(400, "invalid_input", "effectId không được hỗ trợ hoặc thiếu imageUrl.")

        await _admit_compose()
        try:
            out = await run_in_threadpool(_do_filter, image_url, effect_id)
            filename = await run_in_threadpool(store.save, out, "image/png")
        finally:
            _release()

        return JSONResponse(
            {
                "outputUrl": f"{_origin(request)}/images/{filename}",
                "filename": filename,
                "expiresInSeconds": IMAGE_TTL,
                "processing": "filter",
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Xử lý bộ lọc gặp sự cố.")


@app.post("/v1/sessions")
async def create_session(request: Request):
    """Khởi tạo phiên chụp Photobooth nhiều tấm cho một presetId."""
    try:
        _, body = await _read_raw_and_json(request)
        preset_id = body.get("presetId")
        if not isinstance(preset_id, str) or not preset_id:
            raise ApiError(400, "invalid_input", "Thiếu presetId.")
        from core.composition import _load_preset

        try:
            preset = _load_preset(preset_id)
        except CompositionError as exc:
            raise ApiError(exc.status, exc.code, exc.message)

        sess = sessions.create(preset_id, len(preset.slots))
        return JSONResponse(
            {
                "sessionId": sess.session_id,
                "presetId": sess.preset_id,
                "slotCount": sess.slot_count,
                "shotsCount": 0,
                "status": sess.status,
                "expiresInSeconds": SESSION_TTL,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.post("/v1/sessions/{session_id}/shots")
async def add_session_shot(session_id: str, request: Request):
    """Thêm ảnh vừa chụp vào phiên; tự động ghép khi đủ số lượng ô (slotCount)."""
    try:
        _, body = await _read_raw_and_json(request)
        image_url = body.get("imageUrl")
        if not isinstance(image_url, str) or not image_url or len(image_url) > 4096:
            raise ApiError(400, "invalid_input", "Thiếu imageUrl hợp lệ.")
        try:
            sess = sessions.add_shot(session_id, image_url)
        except ValueError as exc:
            raise ApiError(400, "session_full", str(exc))
        if sess is None:
            raise ApiError(404, "session_not_found", "Phiên chụp không tồn tại hoặc đã hết hạn.")

        payload = {
            "sessionId": sess.session_id,
            "presetId": sess.preset_id,
            "slotCount": sess.slot_count,
            "shotsCount": len(sess.shots),
            "status": sess.status,
        }
        if sess.status == "ready":
            await _admit_compose()
            try:
                out, meta = await run_in_threadpool(_do_compose, sess.shots, sess.preset_id)
                filename = await run_in_threadpool(store.save, out, "image/png")
            finally:
                _release()
            sessions.mark_completed(sess.session_id, filename)
            payload.update(
                {
                    "status": "completed",
                    "outputUrl": f"{_origin(request)}/images/{filename}",
                    "filename": filename,
                    "expiresInSeconds": IMAGE_TTL,
                    "sourceImageCount": meta["sourceImageCount"],
                }
            )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Không thể xử lý ảnh trong phiên.")


@app.get("/v1/sessions/{session_id}")
async def get_session(session_id: str, request: Request):
    """Kiểm tra trạng thái phiên chụp Photobooth."""
    try:
        _verify_worker_or_token(request)
        sess = sessions.get(session_id)
        if sess is None:
            raise ApiError(404, "session_not_found", "Phiên chụp không tồn tại hoặc đã hết hạn.")
        data = {
            "sessionId": sess.session_id,
            "presetId": sess.preset_id,
            "slotCount": sess.slot_count,
            "shotsCount": len(sess.shots),
            "status": sess.status,
        }
        if sess.output_filename:
            data["outputUrl"] = f"{_origin(request)}/images/{sess.output_filename}"
            data["filename"] = sess.output_filename
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.post("/generateFilteredImage")
async def locket_generate_filtered_image(request: Request):
    """Endpoint tương thích trực tiếp với luồng ``generateFilteredImage`` của Locket iOS.

    Chấp nhận cả payload chuẩn Firebase callable (``{"data": {...}}``) lẫn JSON phẳng.
    - Nếu là Photobooth / Frame -> ghép ảnh qua ``compose_images``.
    - Nếu là Camera Filter cục bộ -> xử lý qua ``filters.apply_local_filter``.
    - Nếu là AI Filter -> trả về ``501 ai_filter_not_implemented`` (chưa triển khai AI ở giai đoạn này).
    """
    try:
        _, raw_body = await _read_raw_and_json(request)
        payload = raw_body.get("data") if isinstance(raw_body.get("data"), dict) else raw_body

        preset_id = payload.get("presetId") or payload.get("filterId") or payload.get("prompt")
        if not isinstance(preset_id, str) or not preset_id.strip():
            raise ApiError(400, "invalid_input", "Thiếu presetId/filterId/prompt.")
        preset_id = preset_id.strip()

        if preset_id in filters.LOCAL_FILTERS:
            image_url = payload.get("imageUrl")
            if not isinstance(image_url, str) or not image_url:
                raise ApiError(400, "invalid_input", "Thiếu imageUrl cho bộ lọc.")
            await _admit_compose()
            try:
                out = await run_in_threadpool(_do_filter, image_url, preset_id)
                filename = await run_in_threadpool(store.save, out, "image/png")
            finally:
                _release()
            out_url = f"{_origin(request)}/images/{filename}"
            return JSONResponse(
                {
                    "result": {"imageUrl": out_url, "outputUrl": out_url},
                    "outputUrl": out_url,
                    "filename": filename,
                    "expiresInSeconds": IMAGE_TTL,
                    "processing": "filter",
                },
                headers={"Cache-Control": "no-store"},
            )

        # Kiểm tra nếu là AI filter -> chưa triển khai
        if preset_id.startswith("ai_"):
            raise ApiError(501, "ai_filter_not_implemented", "AI Filter chưa được triển khai trong phiên bản này.")

        source_urls = payload.get("imageUrls")
        if not isinstance(source_urls, list) and isinstance(payload.get("imageUrl"), str):
            source_urls = [payload["imageUrl"]]
        if not isinstance(source_urls, list) or len(source_urls) not in (1, 2, 3, 4):
            raise ApiError(400, "invalid_input", "Cần truyền imageUrl hoặc danh sách 1..4 imageUrls.")

        try:
            validate_composition_request(preset_id, len(source_urls))
        except CompositionError as exc:
            raise ApiError(exc.status, exc.code, exc.message)

        await _admit_compose()
        try:
            out, meta = await run_in_threadpool(_do_compose, source_urls, preset_id)
            filename = await run_in_threadpool(store.save, out, "image/png")
        finally:
            _release()

        out_url = f"{_origin(request)}/images/{filename}"
        return JSONResponse(
            {
                "result": {"imageUrl": out_url, "outputUrl": out_url},
                "outputUrl": out_url,
                "filename": filename,
                "expiresInSeconds": IMAGE_TTL,
                "sourceImageCount": meta["sourceImageCount"],
                "slotCount": meta["slotCount"],
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Không thể xử lý yêu cầu generateFilteredImage.")
