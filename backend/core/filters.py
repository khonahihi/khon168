"""Bộ lọc màu và hiệu ứng ảnh cục bộ (không dùng AI) cho KHON168 Backend.

Chạy hoàn toàn trên VPS bằng OpenCV, NumPy và Pillow: không gọi API AI bên thứ ba,
không tốn chi phí token. Hỗ trợ đầy đủ nhóm Camera Filters (``photo_effect_*``)
của KHON168 và các bộ lọc cục bộ kế thừa từ NawStore.
"""
from __future__ import annotations

import hashlib
import io

import cv2
import numpy as np
from PIL import Image, ImageOps

MAX_SIDE = 1600

# Ánh xạ effectId -> tên hàm xử lý cục bộ
LOCAL_FILTERS = {
    # Camera Filters của KHON168 (forceGold.js)
    "photo_effect_co_dien": "film_warm",
    "photo_effect_dem_xanh": "blue_hour",
    "photo_effect_film": "film_vintage",
    "photo_effect_matte": "cam_matte",
    "photo_effect_nhat": "cam_pastel",
    "photo_effect_pastel": "cam_pastel",
    "photo_effect_teal_va_cam": "cam_cinematic",
    "photo_effect_trang_den": "bw_noir",
    "photo_effect_tuong_phan": "cam_ccd",
    "photo_effect_am_ap": "golden_hour",
    "photo_effect_mat_lanh": "cam_moody",
    "photo_effect_am_mat_ong": "golden_hour",
    "photo_effect_blue_hour": "blue_hour",
    "photo_effect_film_nau": "cam_sepia",
    "photo_effect_hong_milk": "cam_bright",
    "photo_effect_lo_sang_film": "cam_disposable",
    "photo_effect_matcha": "cam_film_green",
    "photo_effect_tim_y2k": "neon_glow",
    "photo_effect_xanh_film": "cam_film_green",
    # Bộ lọc cục bộ kế thừa từ NawStore
    "nws_film_vintage": "film_vintage",
    "nws_bw_noir": "bw_noir",
    "nws_pencil_sketch": "pencil_sketch",
    "nws_neon_glow": "neon_glow",
    "nws_cam_disposable": "cam_disposable",
    "nws_cam_ccd": "cam_ccd",
    "nws_cam_digicam": "cam_digicam",
    "nws_cam_polaroid": "cam_polaroid",
    "nws_cam_film_warm": "film_warm",
    "nws_cam_film_green": "cam_film_green",
    "nws_cam_cinematic": "cam_cinematic",
    "nws_cam_sepia": "cam_sepia",
    "nws_cam_pastel": "cam_pastel",
    "nws_cam_matte": "cam_matte",
    "nws_cam_bright": "cam_bright",
    "nws_cam_moody": "cam_moody",
}


class FilterError(Exception):
    """Lỗi khi áp dụng bộ lọc màu cục bộ."""


def _load(data: bytes) -> np.ndarray:
    """Giải mã ảnh đầu vào, xoay theo EXIF và giới hạn cạnh dài nhất MAX_SIDE."""
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > 25_000_000:
            raise FilterError("Kích thước ảnh quá lớn.")
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        return cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)


def _png(bgr: np.ndarray) -> bytes:
    """Mã hóa mảng BGR sang byte PNG."""
    ok, buf = cv2.imencode(".png", bgr)
    if not ok:
        raise FilterError("Không thể mã hóa ảnh PNG.")
    return buf.tobytes()


def _rng(img: np.ndarray, salt: str) -> np.random.Generator:
    """Tạo bộ sinh số ngẫu nhiên ổn định theo nội dung ảnh để hạt film (grain) tự nhiên."""
    seed = int(hashlib.sha256(img[::37, ::37].tobytes() + salt.encode()).hexdigest()[:12], 16)
    return np.random.default_rng(seed)


def _vignette(img: np.ndarray, strength: float) -> np.ndarray:
    """Làm tối nhẹ bốn góc ảnh (hiệu ứng ống kính cổ điển)."""
    h, w = img.shape[:2]
    y, x = np.ogrid[:h, :w]
    d = np.sqrt(((x - w / 2) / (w / 2)) ** 2 + ((y - h / 2) / (h / 2)) ** 2)
    mask = np.clip(1 - strength * (d ** 2) / 2, 0, 1)[..., None]
    return np.clip(img * mask, 0, 255).astype(np.uint8)


def _grain(img: np.ndarray, amount: float, salt: str) -> np.ndarray:
    """Thêm nhiễu hạt phim mịn."""
    noise = _rng(img, salt).normal(0, amount, img.shape[:2] + (1,))
    return np.clip(img.astype(np.float32) + noise, 0, 255).astype(np.uint8)


def _tone(img: np.ndarray, b_gain: float, g_gain: float, r_gain: float, lift: float = 0.0) -> np.ndarray:
    """Chỉnh cân bằng kênh màu BGR và nâng vùng tối (lift)."""
    f = img.astype(np.float32)
    f[..., 0] = f[..., 0] * b_gain + lift
    f[..., 1] = f[..., 1] * g_gain + lift
    f[..., 2] = f[..., 2] * r_gain + lift
    return np.clip(f, 0, 255).astype(np.uint8)


def _fx_golden_hour(img: np.ndarray) -> np.ndarray:
    warm = _tone(img, 0.86, 1.03, 1.16, lift=6.0)
    return _vignette(warm, 0.25)


def _fx_blue_hour(img: np.ndarray) -> np.ndarray:
    cool = _tone(img, 1.18, 1.02, 0.85, lift=4.0)
    return _vignette(cool, 0.35)


def _fx_film_vintage(img: np.ndarray) -> np.ndarray:
    toned = _tone(img, 0.90, 1.01, 1.08, lift=12.0)
    return _grain(_vignette(toned, 0.38), 7.5, "vintage")


def _fx_film_warm(img: np.ndarray) -> np.ndarray:
    toned = _tone(img, 0.84, 1.02, 1.12, lift=10.0)
    return _grain(_vignette(toned, 0.30), 6.0, "warm")


def _fx_bw_noir(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8)).apply(gray)
    bgr = cv2.cvtColor(clahe, cv2.COLOR_GRAY2BGR)
    return _grain(_vignette(bgr, 0.45), 6.0, "noir")


def _fx_pencil_sketch(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    inv = 255 - gray
    blur = cv2.GaussianBlur(inv, (21, 21), 0)
    sketch = cv2.divide(gray, 255 - blur, scale=256.0)
    return cv2.cvtColor(sketch, cv2.COLOR_GRAY2BGR)


def _fx_neon_glow(img: np.ndarray) -> np.ndarray:
    toned = _tone(img, 1.18, 0.90, 1.14, lift=4.0)
    blur = cv2.GaussianBlur(toned, (0, 0), sigmaX=7)
    glow = cv2.addWeighted(toned, 0.82, blur, 0.35, 0)
    return _vignette(glow, 0.32)


def _fx_cam_disposable(img: np.ndarray) -> np.ndarray:
    # Hiệu ứng máy ảnh dùng một lần: hơi ám xanh lá vùng tối + vệt sáng ấm ở góc
    toned = _tone(img, 0.92, 1.06, 1.04, lift=10.0)
    h, w = toned.shape[:2]
    y, x = np.ogrid[:h, :w]
    leak = np.exp(-((x / w - 0.95) ** 2 + (y / h - 0.15) ** 2) * 8.0)[..., None]
    leak_color = np.array([[[25.0, 95.0, 210.0]]], dtype=np.float32)
    out = np.clip(toned.astype(np.float32) + leak * leak_color * 0.45, 0, 255).astype(np.uint8)
    return _grain(_vignette(out, 0.36), 9.0, "disposable")


def _fx_cam_ccd(img: np.ndarray) -> np.ndarray:
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l, a, b = cv2.split(lab)
    l = cv2.createCLAHE(clipLimit=1.8, tileGridSize=(8, 8)).apply(l)
    out = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)
    return _tone(out, 1.04, 1.01, 0.98)


def _fx_cam_digicam(img: np.ndarray) -> np.ndarray:
    return _grain(_tone(img, 1.05, 1.02, 1.00, lift=6.0), 5.0, "digicam")


def _fx_cam_polaroid(img: np.ndarray) -> np.ndarray:
    toned = _tone(img, 0.94, 1.03, 1.05, lift=14.0)
    return _vignette(toned, 0.25)


def _fx_cam_film_green(img: np.ndarray) -> np.ndarray:
    toned = _tone(img, 0.94, 1.10, 0.92, lift=8.0)
    return _grain(_vignette(toned, 0.28), 6.0, "green")


def _fx_cam_cinematic(img: np.ndarray) -> np.ndarray:
    # Tông Teal & Orange nhẹ nhàng
    f = img.astype(np.float32)
    lum = np.mean(f, axis=2, keepdims=True) / 255.0
    f[..., 0] = f[..., 0] * (1.12 - 0.22 * lum[..., 0])
    f[..., 2] = f[..., 2] * (0.92 + 0.20 * lum[..., 0])
    return _vignette(np.clip(f, 0, 255).astype(np.uint8), 0.32)


def _fx_cam_sepia(img: np.ndarray) -> np.ndarray:
    kernel = np.array(
        [[0.131, 0.534, 0.272], [0.168, 0.686, 0.349], [0.189, 0.769, 0.393]],
        dtype=np.float32,
    )
    sepia = cv2.transform(img, kernel)
    return _vignette(np.clip(sepia, 0, 255).astype(np.uint8), 0.30)


def _fx_cam_pastel(img: np.ndarray) -> np.ndarray:
    f = img.astype(np.float32) * 0.88 + 26.0
    return np.clip(f, 0, 255).astype(np.uint8)


def _fx_cam_matte(img: np.ndarray) -> np.ndarray:
    f = img.astype(np.float32) * 0.85 + 22.0
    return _vignette(np.clip(f, 0, 255).astype(np.uint8), 0.20)


def _fx_cam_bright(img: np.ndarray) -> np.ndarray:
    return _tone(img, 1.06, 1.05, 1.10, lift=14.0)


def _fx_cam_moody(img: np.ndarray) -> np.ndarray:
    return _vignette(_tone(img, 1.08, 0.98, 0.86, lift=-4.0), 0.42)


_HANDLERS = {
    "golden_hour": _fx_golden_hour,
    "blue_hour": _fx_blue_hour,
    "film_vintage": _fx_film_vintage,
    "film_warm": _fx_film_warm,
    "bw_noir": _fx_bw_noir,
    "pencil_sketch": _fx_pencil_sketch,
    "neon_glow": _fx_neon_glow,
    "cam_disposable": _fx_cam_disposable,
    "cam_ccd": _fx_cam_ccd,
    "cam_digicam": _fx_cam_digicam,
    "cam_polaroid": _fx_cam_polaroid,
    "cam_film_green": _fx_cam_film_green,
    "cam_cinematic": _fx_cam_cinematic,
    "cam_sepia": _fx_cam_sepia,
    "cam_pastel": _fx_cam_pastel,
    "cam_matte": _fx_cam_matte,
    "cam_bright": _fx_cam_bright,
    "cam_moody": _fx_cam_moody,
}


def apply_local_filter(data: bytes, effect_id: str) -> bytes:
    """Áp dụng bộ lọc màu cục bộ lên dữ liệu ảnh và trả về PNG."""
    fn_name = LOCAL_FILTERS.get(effect_id)
    if not fn_name or fn_name not in _HANDLERS:
        raise FilterError(f"Bộ lọc '{effect_id}' không được hỗ trợ cục bộ.")
    img = _load(data)
    out = _HANDLERS[fn_name](img)
    return _png(out)
