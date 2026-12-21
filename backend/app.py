"""KHON168 Camera, AI Filter & Photobooth Backend — FastAPI service trên VPS.

Cung cấp pipeline xử lý ảnh thống nhất nhưng tách biệt rõ 3 phân hệ:
1. ``standard_camera``: Chuẩn hóa ảnh chụp thường, xóa EXIF/GPS, lưu trữ TTL.
   (Flash, HDR, hẹn giờ, quay video và thư viện ảnh thiết bị do frontend/iOS đảm nhiệm).
2. ``ai_camera``: Tạo/biến đổi ảnh bằng AI thực sự qua Cloudflare Workers AI hoặc Gemini
   (cấu hình qua biến môi trường, ``processing: "ai"``).
3. ``photobooth``: Chụp nhiều ảnh theo phiên (``captureId`` + ``shotIndex``) và ghép khung
   từ thư mục ``images/`` (``processing: "photobooth"``).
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
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from core import ai_providers, filters, fortune, idol_selfie, net, studio
from core.camera_pipeline import PipelineError, process_camera_request
from core.catalog import (
    AI_PRESETS,
    STANDARD_CAMERA_CAPABILITIES,
    build_unified_catalog,
    list_photobooth_presets,
)
from core.composition import (
    DEFAULT_TEMPLATE_DIR,
    CompositionError,
    _load_preset,
    validate_composition_request,
)
from core.session import CaptureError, SessionManager
from core.storage import FileImageStore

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
STUDIO_ADMIN_TOKEN = os.getenv("STUDIO_ADMIN_TOKEN", "").strip()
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
AI_RATE_LIMIT = _int_env("AI_RATE_LIMIT_PER_MINUTE", 10, 1, 120)
DAILY_AI_LIMIT = _int_env("DAILY_AI_LIMIT_PER_DEVICE", 3, 0, 10000)
DAILY_PHOTOBOOTH_LIMIT = _int_env("DAILY_PHOTOBOOTH_LIMIT_PER_DEVICE", 10, 0, 10000)


def _load_user_ai_limits() -> dict[str, int]:
    """Đọc bảng hạn mức AI riêng theo từng tài khoản Locket từ env USER_AI_LIMITS (JSON)."""
    raw = os.getenv("USER_AI_LIMITS", "").strip()
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            return {}
        out: dict[str, int] = {}
        for k, v in obj.items():
            key = str(k).strip().lower().lstrip("@")
            if key and isinstance(v, (int, float)):
                out[key] = max(0, min(100000, int(v)))
        return out
    except Exception:
        return {}


USER_AI_LIMITS: dict[str, int] = _load_user_ai_limits()
MAX_CONCURRENT = _int_env("MAX_CONCURRENT", 4, 1, 16)
COMPOSE_QUEUE_SIZE = _int_env("COMPOSE_QUEUE_SIZE", 100, 1, 500)
COMPOSE_QUEUE_SECONDS = _int_env("COMPOSE_QUEUE_SECONDS", 10, 1, 30)
DOWNLOAD_TIMEOUT = _int_env("DOWNLOAD_TIMEOUT_MS", 8000, 1000, 20000) / 1000
AI_DEADLINE = _int_env("AI_DEADLINE_MS", 40000, 5000, 110000) / 1000
MAX_BODY_BYTES = 64 * 1024
HMAC_SKEW_SECONDS = 300

if IMAGE_STORE_MODE == "r2":
    from core.r2_storage import R2ImageStore

    store = R2ImageStore.from_env(IMAGE_TTL)
else:
    store = FileImageStore(DATA_DIR, IMAGE_TTL)

sessions = SessionManager(ttl_seconds=SESSION_TTL)

_state_lock = threading.Lock()
_local_times: deque[float] = deque()
_ai_times: deque[float] = deque()
_VN_TZ = timezone(timedelta(hours=7))
_daily_usage: dict[tuple[str, str], dict[str, object]] = {}
_in_flight = 0
_ai_in_flight = 0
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


_loaded_usage_dates: set[str] = set()


def _usage_file_path(today: str) -> Path:
    return Path(DATA_DIR) / f"usage_{today}.json"


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _list_usage_dates() -> list[str]:
    """Liệt kê tất cả các ngày (YYYY-MM-DD) đã từng có dữ liệu usage trên R2, ổ đĩa hoặc RAM."""
    dates: set[str] = {_today_vn()}
    with _state_lock:
        for d, _ in _daily_usage.keys():
            if _DATE_RE.match(d):
                dates.add(d)
    try:
        data_path = Path(DATA_DIR)
        if data_path.is_dir():
            for p in data_path.glob("usage_*.json"):
                d = p.stem.removeprefix("usage_")
                if _DATE_RE.match(d):
                    dates.add(d)
    except Exception:
        pass
    if hasattr(store, "client") and hasattr(store, "bucket"):
        try:
            paginator = store.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=store.bucket, Prefix="usage/"):
                for obj in page.get("Contents", []) or []:
                    key = str(obj.get("Key") or "")
                    if key.startswith("usage/") and key.endswith(".json"):
                        d = key[len("usage/") : -len(".json")]
                        if _DATE_RE.match(d):
                            dates.add(d)
        except Exception:
            pass
    return sorted(dates, reverse=True)


def _ensure_usage_loaded(today: str) -> None:
    """Nạp bộ đếm lượt dùng trong ngày từ R2 (nếu bật) hoặc file cục bộ để không mất khi Render restart."""
    if today in _loaded_usage_dates:
        return
    raw_bytes: bytes | None = None
    if hasattr(store, "client") and hasattr(store, "bucket"):
        try:
            obj = store.client.get_object(Bucket=store.bucket, Key=f"usage/{today}.json")
            raw_bytes = obj["Body"].read()
        except Exception:
            raw_bytes = None
    if raw_bytes is None:
        p = _usage_file_path(today)
        if p.is_file():
            try:
                raw_bytes = p.read_bytes()
            except Exception:
                raw_bytes = None
    if raw_bytes:
        try:
            loaded = json.loads(raw_bytes.decode("utf-8"))
            if isinstance(loaded, dict):
                with _state_lock:
                    for dk, bucket in loaded.items():
                        if isinstance(dk, str) and isinstance(bucket, dict):
                            _daily_usage.setdefault((today, dk), bucket)
        except Exception:
            pass
    _loaded_usage_dates.add(today)


def _persist_usage_snapshot(today: str, snapshot: dict[str, dict[str, object]]) -> None:
    """Lưu bộ đếm lượt dùng xuống file cục bộ và Cloudflare R2 (nếu bật)."""
    try:
        payload = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
    except Exception:
        return
    try:
        p = _usage_file_path(today)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
    except Exception:
        pass
    if hasattr(store, "client") and hasattr(store, "bucket"):
        try:
            store.client.put_object(
                Bucket=store.bucket,
                Key=f"usage/{today}.json",
                Body=payload,
                ContentType="application/json",
                CacheControl="no-store",
            )
        except Exception:
            pass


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
        today = _today_vn()
        with _state_lock:
            stale = [k for k in _daily_usage if k[0] != today]
            for k in stale:
                del _daily_usage[k]


def _today_vn() -> str:
    return datetime.now(_VN_TZ).strftime("%Y-%m-%d")


def _device_key(request: Request, payload: dict | None = None, booth_param: str = "") -> str:
    """Xác định khóa định danh người dùng/thiết bị (ưu tiên @username Locket, sau đó uid/boothId/IP)."""
    locket_user = request.headers.get("x-khon-locket-user", "").strip().lower().lstrip("@")
    if locket_user:
        return f"locket:@{locket_user[:60]}"
    locket_uid = request.headers.get("x-khon-locket-uid", "").strip()
    if locket_uid:
        return f"uid:{locket_uid[:60]}"
    raw_id = (
        booth_param
        or request.headers.get("x-khon-device-id", "").strip()
        or (payload.get("deviceId") if isinstance(payload, dict) and isinstance(payload.get("deviceId"), str) else "").strip()
        or (payload.get("device_id") if isinstance(payload, dict) and isinstance(payload.get("device_id"), str) else "").strip()
    )
    if raw_id:
        return f"dev:{raw_id[:64]}"
    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return f"ip:{cf_ip[:64]}"
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return f"ip:{xff.split(',')[0].strip()[:64]}"
    if request.client and request.client.host:
        return f"ip:{request.client.host[:64]}"
    return "ip:unknown"


def _daily_limit_for(category: str, device_key: str = "") -> int:
    if category == "ai":
        if device_key.startswith("locket:@"):
            uname = device_key[len("locket:@"):].lower()
            if uname in USER_AI_LIMITS:
                return USER_AI_LIMITS[uname]
        elif device_key.startswith("uid:"):
            uid = device_key[len("uid:"):].lower()
            if uid in USER_AI_LIMITS:
                return USER_AI_LIMITS[uid]
        elif device_key.startswith("booth:"):
            bid = device_key[len("booth:"):].lower()
            if bid in USER_AI_LIMITS:
                return USER_AI_LIMITS[bid]
        if device_key.lower() in USER_AI_LIMITS:
            return USER_AI_LIMITS[device_key.lower()]
        return DAILY_AI_LIMIT
    return DAILY_PHOTOBOOTH_LIMIT


def _check_daily_quota(device_key: str, category: str) -> None:
    """Kiểm tra người dùng/thiết bị còn lượt sử dụng trong ngày hay không (chưa trừ lượt)."""
    limit = _daily_limit_for(category, device_key)
    if limit <= 0:
        return
    today = _today_vn()
    _ensure_usage_loaded(today)
    with _state_lock:
        stale = [k for k in _daily_usage if k[0] != today]
        for k in stale:
            del _daily_usage[k]
        used = int(_daily_usage.get((today, device_key), {}).get(category, 0))
    if used >= limit:
        label = "AI" if category == "ai" else "Photobooth"
        raise ApiError(
            429,
            "daily_limit_exceeded",
            f"Bạn đã dùng hết {limit} lượt {label} trong hôm nay. Vui lòng quay lại vào ngày mai.",
        )


def _record_daily_usage(device_key: str, category: str, preset_id: str = "") -> int:
    """Ghi nhận 1 lượt sử dụng + tên filter/tính năng sau khi xử lý thành công và trả về số lượt còn lại."""
    limit = _daily_limit_for(category, device_key)
    today = _today_vn()
    _ensure_usage_loaded(today)
    now_hm = datetime.now(_VN_TZ).strftime("%H:%M:%S")
    clean_preset = (preset_id or ("ai_custom" if category == "ai" else "photobooth")).strip()[:80]
    with _state_lock:
        bucket = _daily_usage.setdefault(
            (today, device_key),
            {"ai": 0, "photobooth": 0, "presets": {}, "recent": []},
        )
        bucket[category] = int(bucket.get(category, 0)) + 1
        presets = bucket.setdefault("presets", {})
        if isinstance(presets, dict):
            presets[clean_preset] = int(presets.get(clean_preset, 0)) + 1
        recent = bucket.setdefault("recent", [])
        if isinstance(recent, list):
            recent.insert(0, {"time": now_hm, "category": category, "preset": clean_preset})
            if len(recent) > 20:
                del recent[20:]
        snapshot = {
            dk: {
                "ai": int(b.get("ai", 0)),
                "photobooth": int(b.get("photobooth", 0)),
                "presets": dict(b.get("presets", {})) if isinstance(b.get("presets"), dict) else {},
                "recent": list(b.get("recent", [])) if isinstance(b.get("recent"), list) else [],
            }
            for (d, dk), b in _daily_usage.items()
            if d == today
        }
        remaining = 0 if limit <= 0 else max(0, limit - int(bucket[category]))
    _persist_usage_snapshot(today, snapshot)
    return remaining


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
    title="KHON168 Camera & Photobooth Backend",
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


def _err(status: int, code: str, message: str):
    if status >= 400:
        log.info("error status=%s code=%s msg=%s", status, code, str(message or "")[:280])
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


def _rate_gate(*, is_ai: bool = False) -> None:
    global _in_flight, _ai_in_flight
    with _state_lock:
        if _in_flight >= MAX_CONCURRENT or (is_ai and _ai_in_flight >= max(1, MAX_CONCURRENT - 1)):
            raise ApiError(429, "backend_busy", "Hệ thống đang xử lý ảnh khác, vui lòng thử lại.")
        times = _ai_times if is_ai else _local_times
        limit = AI_RATE_LIMIT if is_ai else LOCAL_RATE_LIMIT
        now = time.monotonic()
        while times and now - times[0] >= 60:
            times.popleft()
        if len(times) >= limit:
            raise ApiError(429, "backend_rate_limited", "Vượt quá giới hạn số lượt xử lý mỗi phút.")
        times.append(now)
        _in_flight += 1
        if is_ai:
            _ai_in_flight += 1


async def _admit_compose() -> None:
    """Hàng đợi FIFO nhẹ cho tác vụ xử lý ảnh cục bộ để không làm nghẽn worker thread."""
    if len(_compose_waiters) >= COMPOSE_QUEUE_SIZE:
        raise ApiError(429, "queue_full", "Hàng đợi xử lý ảnh đang đầy.")
    ticket = object()
    _compose_waiters.append(ticket)
    deadline = time.monotonic() + COMPOSE_QUEUE_SECONDS
    try:
        while time.monotonic() < deadline:
            if _compose_waiters[0] is ticket:
                try:
                    _rate_gate(is_ai=False)
                    return
                except ApiError as exc:
                    if exc.code != "backend_busy":
                        raise
            await asyncio.sleep(0.025)
        raise ApiError(429, "queue_timeout", "Hết thời gian chờ trong hàng đợi xử lý ảnh.")
    finally:
        _compose_waiters.remove(ticket)


def _release(*, is_ai: bool = False) -> None:
    global _in_flight, _ai_in_flight
    with _state_lock:
        _in_flight = max(0, _in_flight - 1)
        if is_ai:
            _ai_in_flight = max(0, _ai_in_flight - 1)


def _extract_single_image_url(payload: dict) -> str | None:
    for key in ("imageUrl", "image_url", "photoUrl", "photo_url", "url", "input_url"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _run_pipeline_sync(**kwargs):
    try:
        return process_camera_request(
            allowed_hosts=ALLOWED_HOSTS,
            download_timeout=DOWNLOAD_TIMEOUT,
            ai_deadline_seconds=AI_DEADLINE,
            **kwargs,
        )
    except PipelineError as exc:
        raise ApiError(exc.status, exc.code, exc.message) from exc


def _render_progress_card(shot_index: int, total_shots: int) -> bytes:
    """Trả về ảnh tiến độ Photobooth (1/N..N-1/N) từ images/slot {i}-{N}.png hoặc vẽ dự phòng."""
    slot_path = DEFAULT_TEMPLATE_DIR / f"slot {shot_index}-{total_shots}.png"
    if slot_path.is_file():
        return slot_path.read_bytes()

    import io
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (720, 720), (15, 20, 34))
    draw = ImageDraw.Draw(im)
    draw.rounded_rectangle([(36, 36), (684, 684)], radius=48, outline=(245, 158, 11), width=6)
    title = f"PHOTOBOOTH  {shot_index} / {total_shots}"
    sub = f"ĐÃ NHẬN ẢNH {shot_index}/{total_shots}"
    hint = "Nhấn X để chụp tấm tiếp theo"
    draw.text((360, 285), title, fill=(245, 158, 11), font=fortune._load_font(44, bold=True), anchor="mm")
    draw.text((360, 360), sub, fill=(248, 250, 252), font=fortune._load_font(30, bold=True), anchor="mm")
    draw.text((360, 425), hint, fill=(148, 163, 184), font=fortune._load_font(22, bold=False), anchor="mm")
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _wants_stream(request: Request | None) -> bool:
    return bool(request and "text/event-stream" in (request.headers.get("accept") or "").lower())


def _capture_response(
    *,
    image_url: str,
    capture_id: str | None,
    shot_index: int,
    total_shots: int,
    complete: bool,
    filename: str | None = None,
    extra: dict | None = None,
    request: Request | None = None,
) -> Response:
    """Định dạng JSON / SSE response thống nhất cho KHON168 client và Locket iOS."""
    url_fields = {
        "imageUrl": image_url,
        "image_url": image_url,
        "outputUrl": image_url,
        "output_url": image_url,
        "url": image_url,
        "filteredImageUrl": image_url,
        "filtered_image_url": image_url,
        "resultUrl": image_url,
        "result_url": image_url,
        "mediaUrl": image_url,
        "media_url": image_url,
    }
    result_obj = {
        "status": 200,
        **url_fields,
        "data": dict(url_fields),
        "khon_shot_index": shot_index,
        "khon_total_shots": total_shots,
        "khon_capture_complete": complete,
        "chunn_shot_index": shot_index,
        "chunn_total_shots": total_shots,
        "chunn_capture_complete": complete,
    }
    if capture_id:
        result_obj["khon_capture_id"] = capture_id
        result_obj["chunn_capture_id"] = capture_id

    body: dict = {
        "result": result_obj,
        "outputUrl": image_url,
        "expiresInSeconds": IMAGE_TTL,
    }
    if filename:
        body["filename"] = filename
    if extra:
        body.update(extra)
    if _wants_stream(request):
        return Response(
            "data: " + json.dumps({"result": result_obj}) + "\n\n",
            media_type="text/event-stream; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ Routes hệ thống & danh mục
@app.get("/health")
async def health():
    """Health check cho Docker, VPS và Cloudflare Worker."""
    ai_cfg = ai_providers.AIConfig.from_env()
    ai_avail = ai_cfg.available_providers()
    tpl_count = len(list(DEFAULT_TEMPLATE_DIR.glob("*.png"))) if DEFAULT_TEMPLATE_DIR.is_dir() else 0
    return JSONResponse(
        {
            "ok": True,
            "service": "khon168-camera-backend",
            "storageMode": IMAGE_STORE_MODE,
            "imageTtlSeconds": IMAGE_TTL,
            "templateCount": tpl_count,
            "localFiltersCount": len(filters.LOCAL_FILTERS),
            "aiEnabled": bool(ai_avail),
            "aiProviders": ai_avail,
            "aiProviderMode": ai_cfg.mode,
            "workerAuthEnabled": bool(WORKER_SHARED_SECRET or VPS_HMAC_SECRET),
            "dailyAiLimitPerDevice": DAILY_AI_LIMIT,
            "dailyPhotoboothLimitPerDevice": DAILY_PHOTOBOOTH_LIMIT,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/v1/usage")
async def usage_stats(request: Request):
    """Thống kê số lượt sử dụng AI và Photobooth theo ngày (giờ VN) và lịch sử các ngày trước."""
    try:
        _verify_worker_or_token(request)
        today = _today_vn()
        req_date = (request.query_params.get("date") or "").strip()
        target_date = req_date if _DATE_RE.match(req_date) else today
        all_dates = _list_usage_dates()
        if target_date not in all_dates:
            all_dates = sorted({*all_dates, target_date}, reverse=True)
        for d in all_dates[:30]:
            _ensure_usage_loaded(d)

        booth_param = (request.query_params.get("d") or "").strip()
        cur_key = _device_key(request, None, booth_param)
        with _state_lock:
            snapshot = [
                (dk, dict(counts))
                for (d, dk), counts in _daily_usage.items()
                if d == target_date
            ]
            history_map: dict[str, dict[str, int]] = {}
            for d in all_dates[:30]:
                day_rows = [counts for (dd, _), counts in _daily_usage.items() if dd == d]
                history_map[d] = {
                    "ai": sum(int(c.get("ai", 0)) for c in day_rows),
                    "photobooth": sum(int(c.get("photobooth", 0)) for c in day_rows),
                    "devices": len(day_rows),
                }
        devices = []
        total_ai = 0
        total_pb = 0
        cur_ai = 0
        cur_pb = 0
        for dk, counts in snapshot:
            ai_used = int(counts.get("ai", 0))
            pb_used = int(counts.get("photobooth", 0))
            ai_limit = _daily_limit_for("ai", dk)
            pb_limit = _daily_limit_for("photobooth", dk)
            presets_used = dict(counts.get("presets", {})) if isinstance(counts.get("presets"), dict) else {}
            recent_used = list(counts.get("recent", [])) if isinstance(counts.get("recent"), list) else []
            total_ai += ai_used
            total_pb += pb_used
            if dk == cur_key:
                cur_ai = ai_used
                cur_pb = pb_used
            devices.append(
                {
                    "deviceKey": dk,
                    "aiUsed": ai_used,
                    "aiLimit": ai_limit,
                    "aiRemaining": max(0, ai_limit - ai_used) if ai_limit > 0 else None,
                    "photoboothUsed": pb_used,
                    "photoboothLimit": pb_limit,
                    "photoboothRemaining": max(0, pb_limit - pb_used) if pb_limit > 0 else None,
                    "presets": presets_used,
                    "recent": recent_used,
                }
            )
        devices.sort(key=lambda item: (item["aiUsed"] + item["photoboothUsed"], item["deviceKey"]), reverse=True)
        cur_ai_limit = _daily_limit_for("ai", cur_key)
        history = [
            {
                "date": d,
                "ai": history_map.get(d, {}).get("ai", 0),
                "photobooth": history_map.get(d, {}).get("photobooth", 0),
                "devices": history_map.get(d, {}).get("devices", 0),
            }
            for d in all_dates[:30]
        ]
        return JSONResponse(
            {
                "ok": True,
                "date": target_date,
                "today": today,
                "timezone": "Asia/Ho_Chi_Minh",
                "availableDates": all_dates,
                "history": history,
                "limits": {
                    "ai": DAILY_AI_LIMIT,
                    "photobooth": DAILY_PHOTOBOOTH_LIMIT,
                },
                "totals": {
                    "ai": total_ai,
                    "photobooth": total_pb,
                    "devices": len(devices),
                },
                "currentDevice": {
                    "deviceKey": cur_key,
                    "aiUsed": cur_ai,
                    "aiLimit": cur_ai_limit,
                    "aiRemaining": max(0, cur_ai_limit - cur_ai) if cur_ai_limit > 0 else None,
                    "photoboothUsed": cur_pb,
                    "photoboothRemaining": max(0, DAILY_PHOTOBOOTH_LIMIT - cur_pb) if DAILY_PHOTOBOOTH_LIMIT > 0 else None,
                },
                "devices": devices,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception as exc:
        log.exception("usage_stats_error")
        return _err(500, "usage_internal_error", f"{type(exc).__name__}: {exc}")


@app.get("/v1/camera/config")
async def camera_config(request: Request):
    """Trả về cấu hình các phân hệ Camera (bao gồm ranh giới Backend vs Frontend)."""
    try:
        _verify_worker_or_token(request)
        ai_cfg = ai_providers.AIConfig.from_env()
        return JSONResponse(
            {
                "project": "KHON168",
                "modes": ["standard_camera", "ai_camera", "photobooth"],
                "standardCamera": STANDARD_CAMERA_CAPABILITIES,
                "aiCamera": {
                    "enabled": bool(ai_cfg.available_providers()),
                    "mode": ai_cfg.mode,
                    "providers": ai_cfg.available_providers(),
                },
                "imageTtlSeconds": IMAGE_TTL,
                "sessionTtlSeconds": SESSION_TTL,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.get("/v1/camera/catalog")
async def camera_catalog(request: Request):
    """Trả về danh mục thống nhất của cả 3 phân hệ Camera, AI và Photobooth."""
    try:
        _verify_worker_or_token(request)
        ai_cfg = ai_providers.AIConfig.from_env()
        data = build_unified_catalog(DEFAULT_TEMPLATE_DIR, ai_providers=ai_cfg.available_providers())
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.get("/v1/presets")
async def list_presets(request: Request):
    """Liệt kê các template Photobooth/Frame hiện có trong thư mục images/."""
    try:
        _verify_worker_or_token(request)
        items = list_photobooth_presets(DEFAULT_TEMPLATE_DIR)
        return JSONResponse({"count": len(items), "presets": items}, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.get("/idol-thumb/{filename}")
@app.head("/idol-thumb/{filename}")
async def serve_idol_thumbnail(filename: str):
    """Phục vụ ảnh thumbnail PNG của Idol Selfie từ thư mục images/."""
    safe_name = Path(filename).name
    if not safe_name.startswith("ai_idol_") or not safe_name.endswith(".png"):
        return _err(404, "not_found", "Không tìm thấy thumbnail idol.")
    path = (DEFAULT_TEMPLATE_DIR / safe_name).resolve()
    if not path.is_file():
        found = next((p.resolve() for p in DEFAULT_TEMPLATE_DIR.rglob(safe_name) if p.is_file()), None)
        if found is None or not found.is_relative_to(DEFAULT_TEMPLATE_DIR):
            return _err(404, "not_found", "Không tìm thấy thumbnail idol.")
        path = found
    return Response(
        content=path.read_bytes(),
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/v1/idol/catalog")
async def idol_catalog(request: Request):
    """Trả về danh sách mẫu Idol Selfie sẵn có (không dùng AI tạo sinh)."""
    try:
        _verify_worker_or_token(request)
        items = idol_selfie.list_idol_selfie_presets(DEFAULT_TEMPLATE_DIR)
        return JSONResponse({"ok": True, "count": len(items), "items": items}, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.post("/v1/idol/compose")
async def idol_compose(request: Request):
    """Ghép ảnh cá nhân với ảnh idol PNG bằng Pillow/OpenCV và lưu kết quả lên R2/store."""
    try:
        _verify_worker_or_token(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_input", "Body phải là JSON object.")
        preset_id = str(body.get("presetId") or body.get("preset_id") or "ai_idol_jack").strip()
        raw_b64 = str(body.get("imageBase64") or body.get("image_base64") or "").strip()
        image_url = str(body.get("imageUrl") or body.get("image_url") or "").strip()

        await _admit_compose()
        try:
            if raw_b64:
                src_bytes = _decode_b64_payload(raw_b64)
            elif image_url:
                def _dl():
                    validated = net.validate_input_url(image_url, ALLOWED_HOSTS, timeout=DOWNLOAD_TIMEOUT)
                    img_data, _ = net.download_image(validated, timeout=DOWNLOAD_TIMEOUT)
                    return img_data
                src_bytes = await run_in_threadpool(_dl)
            else:
                raise ApiError(400, "invalid_input", "Cần cung cấp imageBase64 hoặc imageUrl.")

            out_bytes = await run_in_threadpool(idol_selfie.render_idol_selfie, src_bytes, preset_id, DEFAULT_TEMPLATE_DIR)
            filename = await run_in_threadpool(store.save, out_bytes, "image/png")
        except net.DownloadError as exc:
            raise ApiError(502 if exc.code == "image_download_failed" else 400, exc.code, str(exc))
        except idol_selfie.IdolSelfieError as exc:
            raise ApiError(exc.status, exc.code, exc.message)
        finally:
            _release(is_ai=False)

        out_url = f"{_origin(request)}/images/{filename}"
        return JSONResponse(
            {
                "ok": True,
                "presetId": preset_id,
                "processing": "idol_selfie",
                "filename": filename,
                "imageUrl": out_url,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


@app.api_route("/images/{name}", methods=["GET", "HEAD"])
@app.api_route("/pb-result/{name}", methods=["GET", "HEAD"])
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


# ------------------------------------------------------------------ Routes xử lý ảnh thống nhất
@app.post("/v1/camera/process")
async def camera_process(request: Request):
    """Endpoint thống nhất cho cả 3 phân hệ: standard_camera, ai_camera, photobooth."""
    try:
        _, body = await _read_raw_and_json(request)
        mode = body.get("mode")
        if not isinstance(mode, str) or not mode.strip():
            raise ApiError(400, "invalid_input", "Thiếu trường mode.")
        clean_mode = mode.strip().lower()
        source_urls = body.get("imageUrls") if isinstance(body.get("imageUrls"), list) else None
        if source_urls is None:
            single = _extract_single_image_url(body)
            if single:
                source_urls = [single]
        if not source_urls or len(source_urls) not in (1, 2, 3, 4) or any(not isinstance(u, str) or not u for u in source_urls):
            raise ApiError(400, "invalid_input", "Cần truyền imageUrl hoặc imageUrls (1..4 URL).")

        is_ai = clean_mode == "ai_camera"
        quota_cat = "ai" if is_ai else ("photobooth" if clean_mode == "photobooth" else None)
        dev_key = _device_key(request, body) if quota_cat else ""
        if quota_cat:
            _check_daily_quota(dev_key, quota_cat)
        if is_ai:
            _rate_gate(is_ai=True)
        else:
            await _admit_compose()

        raw_intensity = body.get("intensity", 1.0)
        if isinstance(raw_intensity, bool) or not isinstance(raw_intensity, (int, float)):
            raise ApiError(400, "invalid_input", "intensity phải là số thực trong đoạn [0.0, 1.0].")
        effects_list = body.get("effects")
        if effects_list is not None and not isinstance(effects_list, list):
            raise ApiError(400, "invalid_input", "effects phải là một mảng.")

        try:
            res = await run_in_threadpool(
                _run_pipeline_sync,
                mode=clean_mode,
                source_urls=source_urls,
                preset_id=body.get("presetId"),
                effect_id=body.get("effectId"),
                effects=effects_list,
                intensity=float(raw_intensity),
                prompt=body.get("prompt"),
                preferred_provider=body.get("provider"),
            )
            filename = await run_in_threadpool(store.save, res.data, res.mime)
        finally:
            _release(is_ai=is_ai)

        if quota_cat:
            _record_daily_usage(dev_key, quota_cat, preset_id=preset_id or mode)

        return JSONResponse(
            {
                "outputUrl": f"{_origin(request)}/images/{filename}",
                "filename": filename,
                "expiresInSeconds": IMAGE_TTL,
                "mode": res.mode,
                "processing": res.processing,
                **res.meta,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Xử lý yêu cầu Camera gặp sự cố.")


@app.post("/v1/images/edit")
async def images_edit(request: Request):
    """Endpoint chuyên biệt cho AI Camera / AI Filter (Cloudflare Workers AI hoặc Gemini)."""
    try:
        _, body = await _read_raw_and_json(request)
        image_url = _extract_single_image_url(body)
        effect_id = body.get("effectId")
        prompt = body.get("prompt")
        provider = body.get("provider")
        if not image_url or len(image_url) > 4096:
            raise ApiError(400, "invalid_input", "Thiếu imageUrl hợp lệ.")
        if effect_id is not None and not isinstance(effect_id, str):
            raise ApiError(400, "invalid_input", "effectId phải là chuỗi.")
        if prompt is not None and (not isinstance(prompt, str) or len(prompt) > 4096):
            raise ApiError(400, "invalid_input", "prompt không hợp lệ.")

        dev_key = _device_key(request, body)
        _check_daily_quota(dev_key, "ai")
        _rate_gate(is_ai=True)
        try:
            res = await run_in_threadpool(
                _run_pipeline_sync,
                mode="ai_camera",
                source_urls=[image_url],
                effect_id=effect_id,
                prompt=prompt,
                preferred_provider=provider if isinstance(provider, str) else None,
            )
            filename = await run_in_threadpool(store.save, res.data, res.mime)
        finally:
            _release(is_ai=True)
        _record_daily_usage(dev_key, "ai", preset_id=effect_id or "ai_custom")

        return JSONResponse(
            {
                "outputUrl": f"{_origin(request)}/images/{filename}",
                "filename": filename,
                "expiresInSeconds": IMAGE_TTL,
                "processing": "ai",
                **res.meta,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Xử lý AI Filter gặp sự cố.")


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

        dev_key = _device_key(request, body)
        _check_daily_quota(dev_key, "photobooth")
        await _admit_compose()
        started = time.monotonic()
        try:
            res = await run_in_threadpool(
                _run_pipeline_sync,
                mode="photobooth",
                source_urls=source_urls,
                preset_id=preset_id,
            )
            filename = await run_in_threadpool(store.save, res.data, res.mime)
        finally:
            _release(is_ai=False)
        _record_daily_usage(dev_key, "photobooth", preset_id=preset_id)

        trace = hashlib.sha256(filename.encode()).hexdigest()[:16]
        log.info(
            "compose_ready trace=%s preset=%s slots=%d wait_ms=%d work_ms=%d bytes=%d",
            trace,
            preset_id,
            len(source_urls),
            (started - arrival) * 1000,
            (time.monotonic() - started) * 1000,
            len(res.data),
        )
        return JSONResponse(
            {
                "outputUrl": f"{_origin(request)}/images/{filename}",
                "filename": filename,
                "expiresInSeconds": IMAGE_TTL,
                "sourceImageCount": res.meta["sourceImageCount"],
                "slotCount": res.meta["slotCount"],
                "processing": "photobooth",
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Xử lý ghép ảnh gặp sự cố.")


# ------------------------------------------------------------------ Routes phiên Photobooth
@app.post("/v1/sessions")
async def create_session(request: Request):
    """Khởi tạo phiên chụp Photobooth nhiều tấm cho một presetId."""
    try:
        _, body = await _read_raw_and_json(request)
        preset_id = body.get("presetId")
        if not isinstance(preset_id, str) or not preset_id:
            raise ApiError(400, "invalid_input", "Thiếu presetId.")
        try:
            preset = _load_preset(preset_id)
        except CompositionError as exc:
            raise ApiError(exc.status, exc.code, exc.message)

        capture_id = body.get("captureId") if isinstance(body.get("captureId"), str) else None
        sess = sessions.create(preset_id, len(preset.slots), capture_id=capture_id)
        return JSONResponse(
            {
                "sessionId": sess.session_id,
                "captureId": sess.session_id,
                "presetId": sess.preset_id,
                "slotCount": sess.slot_count,
                "shotsCount": len(sess.shots),
                "nextShot": sess.next_shot,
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
        image_url = _extract_single_image_url(body)
        if not image_url or len(image_url) > 4096:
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
                res = await run_in_threadpool(
                    _run_pipeline_sync,
                    mode="photobooth",
                    source_urls=sess.ordered_shots,
                    preset_id=sess.preset_id,
                )
                filename = await run_in_threadpool(store.save, res.data, res.mime)
            finally:
                _release(is_ai=False)
            sessions.mark_completed(sess.session_id, filename)
            payload.update(
                {
                    "status": "completed",
                    "outputUrl": f"{_origin(request)}/images/{filename}",
                    "filename": filename,
                    "expiresInSeconds": IMAGE_TTL,
                    "sourceImageCount": res.meta["sourceImageCount"],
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
            "captureId": sess.session_id,
            "presetId": sess.preset_id,
            "slotCount": sess.slot_count,
            "shotsCount": len(sess.shots),
            "nextShot": sess.next_shot,
            "complete": sess.complete,
            "status": sess.status,
        }
        if sess.output_filename:
            data["outputUrl"] = f"{_origin(request)}/images/{sess.output_filename}"
            data["filename"] = sess.output_filename
        return JSONResponse(data, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


# ------------------------------------------------------------------ Studio Test Lab (Admin)
def _verify_studio_admin(request: Request) -> None:
    if not STUDIO_ADMIN_TOKEN:
        raise ApiError(404, "studio_disabled", "KHON168 Studio chưa được bật trên server.")
    provided = request.headers.get("x-studio-token", "").strip() or (request.query_params.get("token") or "").strip()
    if not provided or not hmac.compare_digest(provided, STUDIO_ADMIN_TOKEN):
        raise ApiError(401, "unauthorized_studio", "Sai hoặc thiếu STUDIO_ADMIN_TOKEN.")


@app.get("/studio")
async def studio_page():
    if not STUDIO_ADMIN_TOKEN:
        return _err(404, "studio_disabled", "KHON168 Studio chưa được bật trên server.")
    return HTMLResponse(studio.render_studio_html(), headers={"Cache-Control": "no-store"})


@app.get("/studio/api/summary")
async def studio_summary(request: Request):
    try:
        _verify_studio_admin(request)
        ai_cfg = ai_providers.AIConfig.from_env()
        pb = list_photobooth_presets(DEFAULT_TEMPLATE_DIR)
        single_pb = [p["id"] for p in pb if p["slotCount"] == 1][:40]
        test_presets = sorted(filters.LOCAL_FILTERS.keys()) + sorted(fortune.FORTUNE_PRESETS.keys()) + single_pb
        return JSONResponse(
            {
                "templateCount": len(pb),
                "localFiltersCount": len(filters.LOCAL_FILTERS),
                "aiProviders": ai_cfg.available_providers(),
                "testPresets": test_presets,
            },
            headers={"Cache-Control": "no-store"},
        )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)


def _decode_b64_payload(raw_b64: str) -> bytes:
    import base64

    val = (raw_b64 or "").strip()
    if "," in val and val.lower().startswith("data:"):
        val = val.split(",", 1)[1]
    try:
        out = base64.b64decode(val, validate=True)
    except Exception as exc:
        raise ApiError(400, "invalid_input", "Dữ liệu ảnh base64 không hợp lệ.") from exc
    if not out or len(out) > 10 * MIB:
        raise ApiError(400, "invalid_input", "Ảnh phải nhỏ hơn 10MB.")
    return out


@app.post("/studio/api/test")
async def studio_test_run(request: Request):
    try:
        _verify_studio_admin(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_input", "Body phải là JSON object.")
        raw = _decode_b64_payload(str(body.get("imageBase64") or ""))
        preset_id = str(body.get("presetId") or "digicam_ccd").strip()

        def _run_in_memory() -> bytes:
            if preset_id in fortune.FORTUNE_PRESETS:
                return fortune.render_fortune_card(raw, preset_id)
            if preset_id in filters.LOCAL_FILTERS:
                return filters.apply_local_filter(raw, preset_id)
            from core.composition import compose_images

            return compose_images([(raw, "image/png")], preset_id)

        out_bytes = await run_in_threadpool(_run_in_memory)
        import base64

        b64 = base64.b64encode(out_bytes).decode("ascii")
        return JSONResponse({"dataUrl": f"data:image/png;base64,{b64}"}, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except (CompositionError, fortune.FortuneError, filters.FilterError) as exc:
        return _err(400, "studio_test_failed", str(exc))
    except Exception:
        return _err(500, "internal_error", "Không thể chạy test trên Studio.")


@app.post("/studio/api/draft")
async def studio_inspect_draft(request: Request):
    try:
        _verify_studio_admin(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_input", "Body phải là JSON object.")
        raw = _decode_b64_payload(str(body.get("frameBase64") or ""))
        name = str(body.get("name") or "draft_frame")
        info = await run_in_threadpool(studio.inspect_draft_frame, raw, name)
        return JSONResponse(info, headers={"Cache-Control": "no-store"})
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except studio.StudioError as exc:
        return _err(exc.status, exc.code, exc.message)


# ------------------------------------------------------------------ Endpoint tương thích Locket iOS
@app.post("/generateFilteredImage")
async def locket_generate_filtered_image(request: Request):
    """Endpoint tương thích luồng ``generateFilteredImage`` của Locket iOS / Shadowrocket.

    Tự động phân luồng sang đúng phân hệ:
    - AI Camera / AI Filter (``ai_*`` hoặc prompt AI) -> ``ai_camera`` (``processing: "ai"``).
    - Photobooth / Frame (1..4 ảnh theo ``captureId`` + ``shotIndex``) -> ``photobooth`` (``processing: "photobooth"``).
    """
    try:
        _, raw_body = await _read_raw_and_json(request)
        payload = raw_body.get("data") if isinstance(raw_body.get("data"), dict) else raw_body

        preset_id = (
            request.headers.get("x-khon-filter-id")
            or request.headers.get("x-chunn-filter-id")
            or payload.get("filter_id")
            or payload.get("filterId")
            or payload.get("presetId")
            or payload.get("uid")
            or payload.get("id")
            or payload.get("prompt")
        )
        if not isinstance(preset_id, str) or not preset_id.strip():
            raise ApiError(400, "invalid_input", "Thiếu filter_id/presetId.")
        preset_id = preset_id.strip()

        request_id = (
            request.headers.get("x-khon-request-id", "").strip()
            or request.headers.get("x-chunn-request-id", "").strip()
        )
        booth_param = (request.query_params.get("d") or "").strip()
        dev_key = _device_key(request, payload, booth_param)
        capture_id = (
            request.headers.get("x-khon-capture-id", "").strip()
            or request.headers.get("x-chunn-capture-id", "").strip()
            or (payload.get("captureId") if isinstance(payload.get("captureId"), str) else "").strip()
            or (f"{booth_param}:{preset_id}" if booth_param else "")
        )
        raw_shot_idx = (
            request.headers.get("x-khon-shot-index", "").strip()
            or request.headers.get("x-chunn-shot-index", "").strip()
        )

        # 0. Phân hệ Bói Toán cục bộ (miễn phí, không tốn AI)
        if preset_id in fortune.FORTUNE_PRESETS:
            image_url = _extract_single_image_url(payload)
            if not image_url:
                raise ApiError(400, "invalid_input", "Thiếu imageUrl cho Bói Toán.")
            await _admit_compose()
            try:
                def _run_fortune():
                    validated = net.validate_input_url(image_url, ALLOWED_HOSTS, timeout=DOWNLOAD_TIMEOUT)
                    img_data, _ = net.download_image(validated, timeout=DOWNLOAD_TIMEOUT)
                    return fortune.render_fortune_card(img_data, preset_id)

                out_bytes = await run_in_threadpool(_run_fortune)
                filename = await run_in_threadpool(store.save, out_bytes, "image/png")
            except net.DownloadError as exc:
                raise ApiError(502 if exc.code == "image_download_failed" else 400, exc.code, str(exc))
            except fortune.FortuneError as exc:
                raise ApiError(exc.status, exc.code, exc.message)
            finally:
                _release(is_ai=False)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=capture_id or None,
                shot_index=1,
                total_shots=1,
                complete=True,
                filename=filename,
                extra={"processing": "filter", "mode": "fortune"},
                request=request,
            )

        # 0b. Phân hệ Giải Bài Tập AI (Gemini Vision)
        if preset_id == fortune.HOMEWORK_ID:
            image_url = _extract_single_image_url(payload)
            if not image_url:
                raise ApiError(400, "invalid_input", "Thiếu imageUrl cho Giải Bài Tập.")
            _check_daily_quota(dev_key, "ai")
            _rate_gate(is_ai=True)
            try:
                def _run_homework():
                    validated = net.validate_input_url(image_url, ALLOWED_HOSTS, timeout=DOWNLOAD_TIMEOUT)
                    img_data, img_mime = net.download_image(validated, timeout=DOWNLOAD_TIMEOUT)
                    return fortune.solve_homework_on_image(img_data, img_mime)

                out_bytes = await run_in_threadpool(_run_homework)
                filename = await run_in_threadpool(store.save, out_bytes, "image/png")
            except net.DownloadError as exc:
                raise ApiError(502 if exc.code == "image_download_failed" else 400, exc.code, str(exc))
            except fortune.FortuneError as exc:
                raise ApiError(exc.status, exc.code, exc.message)
            finally:
                _release(is_ai=True)
            remaining_ai = _record_daily_usage(dev_key, "ai", preset_id=preset_id)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=capture_id or None,
                shot_index=1,
                total_shots=1,
                complete=True,
                filename=filename,
                extra={"processing": "ai", "mode": "homework", "dailyRemaining": remaining_ai},
                request=request,
            )

        # 0c. Phân hệ Bộ lọc cục bộ (Pillow + OpenCV, miễn phí, không tốn lượt AI)
        if preset_id in filters.LOCAL_FILTERS:
            image_url = _extract_single_image_url(payload)
            if not image_url:
                raise ApiError(400, "invalid_input", "Thiếu imageUrl cho bộ lọc.")
            await _admit_compose()
            try:
                def _run_local_filter():
                    validated = net.validate_input_url(image_url, ALLOWED_HOSTS, timeout=DOWNLOAD_TIMEOUT)
                    img_data, _ = net.download_image(validated, timeout=DOWNLOAD_TIMEOUT)
                    return filters.apply_local_filter(img_data, preset_id)

                out_bytes = await run_in_threadpool(_run_local_filter)
                filename = await run_in_threadpool(store.save, out_bytes, "image/png")
            except net.DownloadError as exc:
                raise ApiError(502 if exc.code == "image_download_failed" else 400, exc.code, str(exc))
            except filters.FilterError as exc:
                raise ApiError(400, "filter_failed", str(exc))
            finally:
                _release(is_ai=False)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=capture_id or None,
                shot_index=1,
                total_shots=1,
                complete=True,
                filename=filename,
                extra={"processing": "filter", "mode": "local_filter", "presetId": preset_id},
                request=request,
            )

        # 0d. Phân hệ Idol Selfie (Pillow + OpenCV, miễn phí, không dùng AI tạo sinh)
        if preset_id in idol_selfie.IDOL_SELFIE_PRESETS:
            image_url = _extract_single_image_url(payload)
            if not image_url:
                raise ApiError(400, "invalid_input", "Thiếu imageUrl cho Idol Selfie.")
            await _admit_compose()
            try:
                def _run_idol_selfie():
                    validated = net.validate_input_url(image_url, ALLOWED_HOSTS, timeout=DOWNLOAD_TIMEOUT)
                    img_data, _ = net.download_image(validated, timeout=DOWNLOAD_TIMEOUT)
                    return idol_selfie.render_idol_selfie(img_data, preset_id, DEFAULT_TEMPLATE_DIR)

                out_bytes = await run_in_threadpool(_run_idol_selfie)
                filename = await run_in_threadpool(store.save, out_bytes, "image/png")
            except net.DownloadError as exc:
                raise ApiError(502 if exc.code == "image_download_failed" else 400, exc.code, str(exc))
            except idol_selfie.IdolSelfieError as exc:
                raise ApiError(exc.status, exc.code, exc.message)
            finally:
                _release(is_ai=False)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=capture_id or None,
                shot_index=1,
                total_shots=1,
                complete=True,
                filename=filename,
                extra={"processing": "idol_selfie", "mode": "idol_selfie", "presetId": preset_id},
                request=request,
            )

        # 1. Phân hệ AI Camera / AI Filter (Cloudflare Workers AI hoặc Gemini)
        prompt_text = payload.get("prompt") if isinstance(payload.get("prompt"), str) else ""
        is_photobooth_tpl = preset_id not in AI_PRESETS and (
            preset_id.startswith(("pb_", "cmt_", "trend_"))
            or (DEFAULT_TEMPLATE_DIR / f"{preset_id}.png").is_file()
            or any(DEFAULT_TEMPLATE_DIR.rglob(f"{preset_id}.png"))
        )
        if preset_id in AI_PRESETS or preset_id.startswith("ai_") or (
            prompt_text and not is_photobooth_tpl
        ):
            image_url = _extract_single_image_url(payload)
            if not image_url:
                raise ApiError(400, "invalid_input", "Thiếu imageUrl cho AI Filter.")
            _check_daily_quota(dev_key, "ai")
            _rate_gate(is_ai=True)
            try:
                res = await run_in_threadpool(
                    _run_pipeline_sync,
                    mode="ai_camera",
                    source_urls=[image_url],
                    effect_id=preset_id if preset_id in AI_PRESETS else None,
                    prompt=prompt_text.strip() or None,
                )
                filename = await run_in_threadpool(store.save, res.data, res.mime)
            finally:
                _release(is_ai=True)
            remaining_ai = _record_daily_usage(dev_key, "ai", preset_id=preset_id)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=capture_id or None,
                shot_index=1,
                total_shots=1,
                complete=True,
                filename=filename,
                extra={
                    "processing": "ai",
                    "mode": "ai_camera",
                    "provider": res.meta.get("provider"),
                    "dailyRemaining": remaining_ai,
                },
                request=request,
            )

        # 3. Phân hệ Photobooth / Khung viền
        try:
            preset = _load_preset(preset_id)
        except CompositionError as exc:
            raise ApiError(exc.status, exc.code, exc.message)

        total_shots = len(preset.slots)
        source_urls = payload.get("imageUrls") or payload.get("image_urls")
        if isinstance(source_urls, list) and not capture_id:
            if len(source_urls) != total_shots:
                raise ApiError(
                    400,
                    "invalid_source_count",
                    f"Preset '{preset_id}' yêu cầu đúng {total_shots} ảnh, nhận được {len(source_urls)}.",
                )
            _check_daily_quota(dev_key, "photobooth")
            await _admit_compose()
            try:
                res = await run_in_threadpool(
                    _run_pipeline_sync,
                    mode="photobooth",
                    source_urls=source_urls,
                    preset_id=preset_id,
                )
                filename = await run_in_threadpool(store.save, res.data, res.mime)
            finally:
                _release(is_ai=False)
            remaining_pb = _record_daily_usage(dev_key, "photobooth", preset_id=preset_id)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=None,
                shot_index=total_shots,
                total_shots=total_shots,
                complete=True,
                filename=filename,
                extra={
                    "processing": "photobooth",
                    "mode": "photobooth",
                    "sourceImageCount": res.meta["sourceImageCount"],
                    "slotCount": res.meta["slotCount"],
                    "dailyRemaining": remaining_pb,
                },
                request=request,
            )

        image_url = _extract_single_image_url(payload)
        if not image_url or len(image_url) > 4096:
            raise ApiError(400, "invalid_input", "Thiếu imageUrl hợp lệ.")

        shot_index = 1
        if raw_shot_idx:
            try:
                shot_index = int(raw_shot_idx)
            except ValueError:
                raise ApiError(400, "invalid_shot_index", "X-Chunn-Shot-Index phải là số nguyên.")
        elif isinstance(payload.get("shotIndex"), int):
            shot_index = payload["shotIndex"]
        elif booth_param and capture_id:
            existing = sessions.get(capture_id)
            shot_index = (len(existing.shots) + 1) if (existing and not existing.complete and len(existing.shots) < total_shots) else 1
            if existing and existing.complete:
                sessions.delete(capture_id)

        if not capture_id:
            if total_shots != 1:
                raise ApiError(
                    400,
                    "missing_capture_id",
                    f"Preset '{preset_id}' ({total_shots} ảnh) yêu cầu X-Chunn-Capture-Id.",
                )
            _check_daily_quota(dev_key, "photobooth")
            await _admit_compose()
            try:
                res = await run_in_threadpool(
                    _run_pipeline_sync,
                    mode="photobooth",
                    source_urls=[image_url],
                    preset_id=preset_id,
                )
                filename = await run_in_threadpool(store.save, res.data, res.mime)
            finally:
                _release(is_ai=False)
            remaining_pb = _record_daily_usage(dev_key, "photobooth", preset_id=preset_id)
            out_url = f"{_origin(request)}/images/{filename}"
            return _capture_response(
                image_url=out_url,
                capture_id=None,
                shot_index=1,
                total_shots=1,
                complete=True,
                filename=filename,
                extra={
                    "processing": "photobooth",
                    "mode": "photobooth",
                    "sourceImageCount": res.meta["sourceImageCount"],
                    "slotCount": res.meta["slotCount"],
                    "dailyRemaining": remaining_pb,
                },
                request=request,
            )

        _check_daily_quota(dev_key, "photobooth")
        session = sessions.get_or_create(capture_id, preset_id, total_shots)
        with session.lock:
            try:
                cached, should_compose = sessions.prepare_capture_shot(
                    session,
                    request_id=request_id,
                    preset_id=preset_id,
                    shot_index=shot_index,
                    image_url=image_url,
                )
            except CaptureError as exc:
                raise ApiError(exc.status, exc.code, exc.message)

            if cached is not None:
                resp_url = cached.output_url or cached.image_url
                if cached.output_filename:
                    resp_url = f"{_origin(request)}/images/{cached.output_filename}"
                return _capture_response(
                    image_url=resp_url,
                    capture_id=cached.capture_id,
                    shot_index=cached.shot_index,
                    total_shots=cached.total_shots,
                    complete=cached.complete,
                    filename=cached.output_filename,
                    extra={
                        "idempotentReplay": True,
                        "processing": "photobooth",
                        "mode": "photobooth",
                        "sourceImageCount": cached.source_image_count,
                        "slotCount": cached.total_shots,
                    },
                    request=request,
                )

            if not should_compose:
                try:
                    await run_in_threadpool(
                        net.validate_input_url,
                        image_url,
                        ALLOWED_HOSTS,
                        min(3.0, DOWNLOAD_TIMEOUT),
                    )
                except net.DownloadError as exc:
                    status = 502 if exc.code == "image_download_failed" else 400
                    raise ApiError(status, exc.code, str(exc))

                rec = sessions.commit_capture_shot(
                    session,
                    request_id=request_id,
                    shot_index=shot_index,
                    image_url=image_url,
                )
                card_bytes = await run_in_threadpool(_render_progress_card, rec.shot_index, rec.total_shots)
                card_name = await run_in_threadpool(store.save, card_bytes, "image/png")
                card_url = f"{_origin(request)}/images/{card_name}"
                return _capture_response(
                    image_url=card_url,
                    capture_id=rec.capture_id,
                    shot_index=rec.shot_index,
                    total_shots=rec.total_shots,
                    complete=False,
                    filename=card_name,
                    extra={
                        "processing": "photobooth",
                        "mode": "photobooth",
                        "sourceImageCount": rec.source_image_count,
                        "slotCount": rec.total_shots,
                    },
                    request=request,
                )

            shots_to_compose = [session.shots[i] for i in range(1, total_shots)] + [image_url]
            await _admit_compose()
            try:
                res = await run_in_threadpool(
                    _run_pipeline_sync,
                    mode="photobooth",
                    source_urls=shots_to_compose,
                    preset_id=preset_id,
                )
                filename = await run_in_threadpool(store.save, res.data, res.mime)
            finally:
                _release(is_ai=False)

            remaining_pb = _record_daily_usage(dev_key, "photobooth", preset_id=preset_id)
            out_url = f"{_origin(request)}/images/{filename}"
            rec = sessions.commit_capture_shot(
                session,
                request_id=request_id,
                shot_index=shot_index,
                image_url=image_url,
                output_filename=filename,
                output_url=out_url,
            )
            return _capture_response(
                image_url=out_url,
                capture_id=rec.capture_id,
                shot_index=rec.shot_index,
                total_shots=rec.total_shots,
                complete=True,
                filename=filename,
                extra={
                    "processing": "photobooth",
                    "mode": "photobooth",
                    "sourceImageCount": res.meta["sourceImageCount"],
                    "slotCount": res.meta["slotCount"],
                    "dailyRemaining": remaining_pb,
                },
                request=request,
            )
    except ApiError as exc:
        return _err(exc.status, exc.code, exc.message)
    except Exception:
        return _err(500, "internal_error", "Không thể xử lý yêu cầu generateFilteredImage.")
