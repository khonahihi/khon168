"""Bộ lọc màu cục bộ và giả lập máy ảnh DigiCam / Film (không dùng AI) cho KHON168.

Chạy hoàn toàn trên VPS bằng OpenCV, NumPy và Pillow: không gọi API AI bên thứ ba,
không tốn chi phí token. Kết quả luôn được gắn nhãn ``processing: "filter"`` để
phân biệt rõ với ảnh tạo/biến đổi bằng AI thực sự (``processing: "ai"``).

Hỗ trợ đầy đủ:
- 19 bộ lọc ``photo_effect_*`` của KHON168.
- Các chế độ DigiCam chuyên biệt: CCD, Digital Camera, Disposable, Film, Retro 70s,
  Polaroid, VHS, Lomo, Cross-Process, Infrared, Night Flash, Pastel, Matte, Bright, Moody.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import io

import cv2
import numpy as np
from PIL import Image, ImageOps

MAX_SIDE = 1600

# Ánh xạ thống nhất effectId (KHON168 photo_effect_* + digicam_*) -> tên hàm xử lý cục bộ
LOCAL_FILTERS = {
    # 1. Nhóm DigiCam & Film chuẩn hóa của KHON168
    "digicam_ccd": "cam_ccd",
    "digicam_digital": "cam_digicam",
    "digicam_disposable": "cam_disposable",
    "digicam_film_warm": "cam_film_warm",
    "digicam_film_green": "cam_film_green",
    "digicam_film_vintage": "film_vintage",
    "digicam_retro70": "cam_retro70",
    "digicam_polaroid": "cam_polaroid",
    "digicam_vhs": "cam_vhs",
    "digicam_lomo": "cam_lomo",
    "digicam_cross": "cam_cross",
    "digicam_cinematic": "cam_cinematic",
    "digicam_sepia": "cam_sepia",
    "digicam_pastel": "cam_pastel",
    "digicam_matte": "cam_matte",
    "digicam_bright": "cam_bright",
    "digicam_moody": "cam_moody",
    "digicam_infrared": "cam_infrared",
    "digicam_nightflash": "cam_nightflash",
    "digicam_noir": "bw_noir",
    # 2. Nhóm Camera Filters gốc của KHON168 (forceGold.js)
    "photo_effect_co_dien": "cam_retro70",
    "photo_effect_dem_xanh": "cam_nightflash",
    "photo_effect_film": "cam_film_warm",
    "photo_effect_matte": "cam_matte",
    "photo_effect_nhat": "cam_pastel",
    "photo_effect_pastel": "cam_pastel",
    "photo_effect_teal_va_cam": "cam_cinematic",
    "photo_effect_trang_den": "bw_noir",
    "photo_effect_tuong_phan": "cam_ccd",
    "photo_effect_am_ap": "golden_hour",
    "photo_effect_mat_lanh": "cam_moody",
    "photo_effect_am_mat_ong": "cam_film_warm",
    "photo_effect_blue_hour": "blue_hour",
    "photo_effect_film_nau": "cam_sepia",
    "photo_effect_hong_milk": "cam_bright",
    "photo_effect_lo_sang_film": "cam_disposable",
    "photo_effect_matcha": "cam_film_green",
    "photo_effect_tim_y2k": "cam_digicam",
    "photo_effect_xanh_film": "cam_film_green",
    # 3. Hiệu ứng nghệ thuật cục bộ bổ sung
    "fx_pencil_sketch": "pencil_sketch",
    "fx_neon_glow": "neon_glow",
    "fx_golden_hour": "golden_hour",
}


class FilterError(Exception):
    """Lỗi xảy ra khi giải mã hoặc áp dụng bộ lọc cục bộ."""


def _load(data: bytes) -> np.ndarray:
    """Giải mã ảnh đầu vào, xoay đúng chiều EXIF và giới hạn cạnh tối đa MAX_SIDE."""
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > 25_000_000:
            raise FilterError("Kích thước ảnh quá lớn.")
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        return cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)


def _png(bgr: np.ndarray) -> bytes:
    """Mã hóa mảng BGR sang PNG sạch metadata."""
    ok, buf = cv2.imencode(".png", bgr)
    if not ok:
        raise FilterError("Không thể mã hóa ảnh PNG.")
    return buf.tobytes()


def _rng(img: np.ndarray, salt: str) -> np.random.Generator:
    """Sinh seed ngẫu nhiên ổn định theo nội dung ảnh để hạt nhiễu tái lập được."""
    seed = int(hashlib.sha256(img[::37, ::37].tobytes() + salt.encode()).hexdigest()[:12], 16)
    return np.random.default_rng(seed)


def _f(img: np.ndarray) -> np.ndarray:
    return img.astype(np.float32) / 255.0


def _u8(f: np.ndarray) -> np.ndarray:
    return np.clip(f * 255.0, 0, 255).astype(np.uint8)


def _sat(f: np.ndarray, amount: float) -> np.ndarray:
    gray = (f[..., 0] * 0.114 + f[..., 1] * 0.587 + f[..., 2] * 0.299)[..., None]
    return np.clip(gray + (f - gray) * amount, 0, 1)


def _contrast(f: np.ndarray, amount: float, pivot: float = 0.5) -> np.ndarray:
    return np.clip((f - pivot) * amount + pivot, 0, 1)


def _vignette(img: np.ndarray, strength: float) -> np.ndarray:
    """Làm tối nhẹ bốn góc ảnh (vignette)."""
    h, w = img.shape[:2]
    y, x = np.ogrid[:h, :w]
    d = np.sqrt(((x - w / 2) / (w / 2)) ** 2 + ((y - h / 2) / (h / 2)) ** 2)
    mask = np.clip(1 - strength * (d ** 2) / 2, 0, 1)[..., None]
    return np.clip(img * mask, 0, 255).astype(np.uint8)


def _screen(base: np.ndarray, light: np.ndarray) -> np.ndarray:
    b = base.astype(np.float32) / 255.0
    l = light.astype(np.float32) / 255.0
    return np.clip((1 - (1 - b) * (1 - l)) * 255.0, 0, 255).astype(np.uint8)


def _grain(img: np.ndarray, f: np.ndarray, salt: str, amount: float) -> np.ndarray:
    """Thêm hạt film mịn tự nhiên."""
    rng = _rng(img, salt)
    h, w = f.shape[:2]
    g = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 0.7)
    return np.clip(f + g[..., None] * amount, 0, 1)


def _radial(h: int, w: int, cx: float = 0.5, cy: float = 0.45, r: float = 0.6) -> np.ndarray:
    y, x = np.ogrid[:h, :w]
    d = np.sqrt(((x / w - cx) / r) ** 2 + ((y / h - cy) / r) ** 2)
    return np.clip(1 - d, 0, 1).astype(np.float32)


def _bloom(f: np.ndarray, threshold: float = 0.75, amount: float = 0.5) -> np.ndarray:
    """Tạo quầng sáng dịu quanh vùng highlight (đặc trưng cảm biến CCD cũ)."""
    bright = np.clip((f - threshold) / (1 - threshold), 0, 1)
    sigma = max(f.shape[:2]) / 60.0
    return np.clip(f + cv2.GaussianBlur(bright, (0, 0), sigma) * amount, 0, 1)


def _date_stamp(img: np.ndarray, text: str | None = None) -> np.ndarray:
    """In dấu ngày tháng kiểu LED cam ở góc dưới bên phải giống máy ảnh phim/compact."""
    h, w = img.shape[:2]
    if text is None:
        now = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=7)))
        text = now.strftime("'%y %m %d")
    scale = max(0.6, w / 900.0)
    thick = max(1, int(round(scale * 2)))
    (tw, _), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_DUPLEX, scale, thick)
    org = (max(8, w - tw - int(w * 0.05)), max(20, h - int(h * 0.05)))
    glow = np.zeros_like(img)
    cv2.putText(glow, text, org, cv2.FONT_HERSHEY_DUPLEX, scale, (40, 140, 255), thick + 3, cv2.LINE_AA)
    out = _screen(img, cv2.GaussianBlur(glow, (0, 0), 3))
    cv2.putText(out, text, org, cv2.FONT_HERSHEY_DUPLEX, scale, (60, 170, 255), thick, cv2.LINE_AA)
    return out


# ------------------------------------------------------------------ Các thuật toán DigiCam & Film
def cam_disposable(img: np.ndarray) -> np.ndarray:
    """Máy ảnh dùng một lần (Disposable): tông ấm, flash gắt ở tâm, hạt film, tối góc, date stamp."""
    f = _f(img)
    h, w = f.shape[:2]
    f = f * np.array([0.88, 1.0, 1.1], np.float32) + np.array([0.0, 0.02, 0.04], np.float32)
    f = np.clip(f + _radial(h, w, r=0.55)[..., None] * 0.18, 0, 1)
    f = _contrast(_sat(f, 1.15), 1.12)
    f = _grain(img, f, "disposable", 0.045)
    return _date_stamp(_vignette(_u8(f), 0.9))


def cam_ccd(img: np.ndarray) -> np.ndarray:
    """Máy ảnh CCD đầu những năm 2000: ám xanh cyan nhẹ, bloom vùng sáng, nét số."""
    f = _f(img)
    f = f * np.array([1.08, 1.03, 0.92], np.float32) + np.array([0.03, 0.02, 0.0], np.float32)
    f = _bloom(_contrast(f, 1.1), 0.7, 0.55)
    blur = cv2.GaussianBlur(f, (0, 0), 1.2)
    f = np.clip(f * 1.5 - blur * 0.5, 0, 1)
    rng = _rng(img, "ccd")
    f = np.clip(f + rng.normal(0, 0.015, f.shape).astype(np.float32), 0, 1)
    return _u8(f)


def cam_digicam(img: np.ndarray) -> np.ndarray:
    """DigiCam Y2K: màu rực, flash giữa khung, hơi ám hồng magenta, tăng nét và date stamp."""
    f = _f(img)
    h, w = f.shape[:2]
    f = _sat(f, 1.35) * np.array([1.04, 0.97, 1.05], np.float32)
    f = np.clip(f + _radial(h, w, r=0.5)[..., None] * 0.12, 0, 1)
    blur = cv2.GaussianBlur(f, (0, 0), 1.5)
    f = _contrast(np.clip(f * 1.6 - blur * 0.6, 0, 1), 1.1)
    return _date_stamp(_vignette(_u8(f), 0.35))


def cam_retro70(img: np.ndarray) -> np.ndarray:
    """Ảnh in thập niên 70: phai màu nhẹ, ám cam nâu ấm, vùng tối ngả xanh lá."""
    f = _f(img)
    f = 0.07 + _contrast(f, 0.85) * 0.85
    b, g, r = cv2.split(f)
    r = np.clip(r * 1.1 + 0.03, 0, 1)
    g = np.clip(g * 1.0 + 0.02, 0, 1)
    b = np.clip(b * 0.78, 0, 1)
    f = _sat(cv2.merge([b, g, r]), 0.85)
    return _vignette(_u8(_grain(img, f, "70s", 0.03)), 0.5)


def cam_polaroid(img: np.ndarray) -> np.ndarray:
    """Phim lấy liền Polaroid: tương phản dịu, vùng sáng kem, vùng tối ngả cyan."""
    f = _f(img)
    shadow = np.clip(1 - f.mean(axis=2, keepdims=True) * 1.6, 0, 1)
    f = f + shadow * np.array([0.06, 0.04, -0.01], np.float32)
    f = 0.06 + f * 0.88
    f = f * np.array([0.94, 1.0, 1.04], np.float32)
    return _vignette(_u8(_sat(_contrast(f, 0.92), 0.9)), 0.35)


def cam_film_warm(img: np.ndarray) -> np.ndarray:
    """Cuộn phim tông vàng ấm."""
    f = _f(img)
    f = f * np.array([0.85, 1.0, 1.1], np.float32) + np.array([0.0, 0.03, 0.05], np.float32)
    f = 0.04 + _contrast(_sat(f, 1.1), 1.05) * 0.93
    return _vignette(_u8(_grain(img, f, "warmfilm", 0.035)), 0.4)


def cam_film_green(img: np.ndarray) -> np.ndarray:
    """Cuộn phim tông lạnh với bóng tối ám xanh lá (Fuji / Matcha look)."""
    f = _f(img)
    shadow = np.clip(1 - f.mean(axis=2, keepdims=True) * 1.8, 0, 1)
    f = f + shadow * np.array([0.0, 0.05, -0.01], np.float32)
    f = 0.05 + _sat(f, 0.85) * 0.9
    f = f * np.array([1.0, 1.02, 0.95], np.float32)
    return _vignette(_u8(_grain(img, f, "greenfilm", 0.035)), 0.4)


def cam_cinematic(img: np.ndarray) -> np.ndarray:
    """Điện ảnh Teal & Orange kèm viền đen letterbox."""
    f = _f(img)
    lum = f.mean(axis=2, keepdims=True)
    teal = np.array([0.55, 0.42, 0.1], np.float32)
    orange = np.array([0.15, 0.45, 0.85], np.float32)
    tint = teal * (1 - lum) + orange * lum
    f = _contrast(f * 0.8 + tint * 0.2, 1.15)
    out = _vignette(_u8(_sat(f, 1.05)), 0.5)
    h = out.shape[0]
    bar = int(h * 0.07)
    if bar > 0:
        out[:bar] = 0
        out[h - bar:] = 0
    return out


def cam_sepia(img: np.ndarray) -> np.ndarray:
    """Ảnh nâu cổ điển Sepia."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gray = 0.08 + _contrast(gray, 0.95) * 0.86
    f = np.stack([gray * 0.72, gray * 0.88, gray * 1.05], -1)
    return _vignette(_u8(_grain(img, np.clip(f, 0, 1), "sepia", 0.04)), 0.7)


def cam_vhs(img: np.ndarray) -> np.ndarray:
    """Băng VHS: lệch kênh màu RGB, đường quét ngang scanlines, nhiễu tracking và chữ PLAY >."""
    f = _f(img)
    h, w = f.shape[:2]
    shift = max(2, w // 160)
    b, g, r = cv2.split(f)
    r = np.roll(r, -shift, axis=1)
    b = np.roll(b, shift, axis=1)
    f = cv2.merge([b, g, r])
    f = cv2.GaussianBlur(f, (0, 0), 0.9)
    f = _sat(f, 1.2) * 0.95 + 0.03
    lines = (np.arange(h) % 3 == 0).astype(np.float32)[:, None, None]
    f = f * (1 - lines * 0.18)
    rng = _rng(img, "vhs")
    band = int(rng.uniform(h * 0.6, h * 0.9))
    bh = max(2, h // 120)
    end_b = min(h, band + bh)
    if end_b > band:
        f[band:end_b] = np.clip(
            f[band:end_b] + rng.normal(0.15, 0.1, (end_b - band, w, 3)).astype(np.float32),
            0,
            1,
        )
    out = _u8(f)
    scale = max(0.6, w / 900.0)
    cv2.putText(
        out,
        "PLAY >",
        (int(w * 0.05), int(h * 0.09)),
        cv2.FONT_HERSHEY_SIMPLEX,
        scale,
        (255, 255, 255),
        max(1, int(scale * 2)),
        cv2.LINE_AA,
    )
    return out


def cam_lomo(img: np.ndarray) -> np.ndarray:
    """Lomography: màu bão hòa cao, tương phản gắt, tối góc mạnh."""
    f = _contrast(_sat(_f(img), 1.45), 1.25)
    f = f * np.array([0.95, 1.0, 1.05], np.float32)
    return _vignette(_u8(f), 1.4)


def cam_cross(img: np.ndarray) -> np.ndarray:
    """Cross-process: vùng sáng ám vàng xanh, vùng tối ngả xanh dương."""
    f = _f(img)
    b, g, r = cv2.split(f)
    r = np.clip(1 / (1 + np.exp(-(r - 0.5) * 6)), 0, 1)
    g = np.clip(g * 1.08 + 0.03, 0, 1)
    b = np.clip(b * 0.7 + 0.12, 0, 1)
    return _vignette(_u8(_sat(cv2.merge([b, g, r]), 1.2)), 0.45)


def cam_pastel(img: np.ndarray) -> np.ndarray:
    """Pastel dịu: sáng nhẹ, giảm tương phản, ám hồng tím."""
    f = _f(img)
    f = 0.12 + _sat(_contrast(f, 0.8), 0.75) * 0.88
    f = f * np.array([1.03, 0.98, 1.05], np.float32)
    return _u8(_bloom(f, 0.8, 0.25))


def cam_matte(img: np.ndarray) -> np.ndarray:
    """Matte: nâng điểm đen, làm phẳng tương phản, màu dịu."""
    f = _f(img)
    f = 0.1 + _sat(_contrast(f, 0.88), 0.88) * 0.84
    return _u8(f)


def cam_bright(img: np.ndarray) -> np.ndarray:
    """Tông sáng trong (high-key)."""
    f = _f(img)
    f = np.power(np.clip(f, 0, 1), 0.78)
    f = _sat(f, 1.05) * np.array([1.03, 1.0, 0.98], np.float32)
    return _u8(_contrast(f, 0.95, 0.6))


def cam_moody(img: np.ndarray) -> np.ndarray:
    """Moody trầm tối: hạ sáng, giảm bão hòa, bóng tối ám xanh rêu."""
    f = _f(img)
    f = np.power(np.clip(f, 0, 1), 1.25)
    shadow = np.clip(1 - f.mean(axis=2, keepdims=True) * 2, 0, 1)
    f = f + shadow * np.array([0.04, 0.03, -0.01], np.float32)
    f = _sat(_contrast(f, 1.08), 0.72)
    return _vignette(_u8(f), 0.8)


def cam_infrared(img: np.ndarray) -> np.ndarray:
    """Hồng ngoại (Infrared): chuyển sắc xanh lá cây sang hồng magenta."""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    hue = hsv[..., 0]
    green = ((hue > 25) & (hue < 95)).astype(np.float32)
    green = cv2.GaussianBlur(green, (0, 0), 2)
    hsv[..., 0] = (hue * (1 - green) + 165 * green) % 180
    hsv[..., 1] = np.clip(hsv[..., 1] * (1 + 0.35 * green), 0, 255)
    out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    return _u8(_contrast(_f(out), 1.08))


def cam_nightflash(img: np.ndarray) -> np.ndarray:
    """Flash ban đêm: chủ thể giữa khung sáng bật, hậu cảnh tối dần, cân bằng trắng lạnh."""
    f = _f(img)
    h, w = f.shape[:2]
    spot = _radial(h, w, cy=0.42, r=0.62)[..., None]
    f = f * (0.35 + 0.85 * spot) + spot * 0.08
    f = f * np.array([1.06, 1.0, 0.95], np.float32)
    f = _contrast(_sat(f, 1.1), 1.18)
    return _u8(_grain(img, f, "night", 0.03))


# ------------------------------------------------------------------ Các bộ lọc cục bộ bổ sung
def film_vintage(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    f = f * np.array([0.90, 1.01, 1.08], np.float32) + np.array([0.04, 0.04, 0.04], np.float32)
    return _vignette(_u8(_grain(img, np.clip(f, 0, 1), "vintage", 0.03)), 0.38)


def bw_noir(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8)).apply(gray)
    bgr = cv2.cvtColor(clahe, cv2.COLOR_GRAY2BGR)
    return _vignette(_u8(_grain(img, _f(bgr), "noir", 0.025)), 0.45)


def pencil_sketch(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    inv = 255 - gray
    blur = cv2.GaussianBlur(inv, (21, 21), 0)
    sketch = cv2.divide(gray, 255 - blur, scale=256.0)
    return cv2.cvtColor(sketch, cv2.COLOR_GRAY2BGR)


def neon_glow(img: np.ndarray) -> np.ndarray:
    f = _f(img) * np.array([1.18, 0.90, 1.14], np.float32) + 0.015
    toned = _u8(np.clip(f, 0, 1))
    blur = cv2.GaussianBlur(toned, (0, 0), sigmaX=7)
    glow = cv2.addWeighted(toned, 0.82, blur, 0.35, 0)
    return _vignette(glow, 0.32)


def golden_hour(img: np.ndarray) -> np.ndarray:
    f = _f(img) * np.array([0.86, 1.03, 1.16], np.float32) + 0.025
    return _vignette(_u8(np.clip(f, 0, 1)), 0.25)


def blue_hour(img: np.ndarray) -> np.ndarray:
    f = _f(img) * np.array([1.18, 1.02, 0.85], np.float32) + 0.015
    return _vignette(_u8(np.clip(f, 0, 1)), 0.35)


_HANDLERS = {
    "cam_disposable": cam_disposable,
    "cam_ccd": cam_ccd,
    "cam_digicam": cam_digicam,
    "cam_retro70": cam_retro70,
    "cam_polaroid": cam_polaroid,
    "cam_film_warm": cam_film_warm,
    "cam_film_green": cam_film_green,
    "cam_cinematic": cam_cinematic,
    "cam_sepia": cam_sepia,
    "cam_vhs": cam_vhs,
    "cam_lomo": cam_lomo,
    "cam_cross": cam_cross,
    "cam_pastel": cam_pastel,
    "cam_matte": cam_matte,
    "cam_bright": cam_bright,
    "cam_moody": cam_moody,
    "cam_infrared": cam_infrared,
    "cam_nightflash": cam_nightflash,
    "film_vintage": film_vintage,
    "bw_noir": bw_noir,
    "pencil_sketch": pencil_sketch,
    "neon_glow": neon_glow,
    "golden_hour": golden_hour,
    "blue_hour": blue_hour,
}


def apply_local_filter(data: bytes, effect_id: str) -> bytes:
    """Áp dụng bộ lọc DigiCam/Camera cục bộ lên dữ liệu ảnh và trả về PNG."""
    fn_name = LOCAL_FILTERS.get(effect_id)
    if not fn_name or fn_name not in _HANDLERS:
        raise FilterError(f"Bộ lọc '{effect_id}' không được hỗ trợ cục bộ.")
    try:
        img = _load(data)
    except FilterError:
        raise
    except Exception as exc:
        raise FilterError("Ảnh đầu vào không hợp lệ.") from exc
    out = _HANDLERS[fn_name](img)
    return _png(out)
