"""Hệ thống hiệu ứng hình ảnh và Effect Pipeline cho KHON168.

Cung cấp:
1. Các hiệu ứng nghệ thuật & ánh sáng sáng tạo (Watercolor, Cartoon, Pixel Blocks,
   Disco, Underwater, Fireworks, Snow Fall, Neon Glow, Pencil Sketch, Golden Hour,
   Cutesy, Sweet Hearts, Love Bug...).
2. Các hiệu ứng DigiCam & Film (CCD, Digital Y2K, Disposable, Retro 70s, Polaroid,
   VHS, Lomo, Cross-Process, Infrared, Night Flash, Noir, Film Vintage...).
3. Các lớp hiệu ứng thành phần (Blur, Bloom Glow, Film Grain, Vignette, Light Leak,
   Chromatic Aberration, Date Stamp) để kết hợp nhiều lớp trong Effect Pipeline.
4. Bộ thực thi ``apply_effect_pipeline`` giải mã 1 lần, chạy chuỗi hiệu ứng tuần tự
   với cường độ ``intensity`` (0.0..1.0) và xuất PNG sạch metadata.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import io
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

MAX_SIDE = 1600
MAX_PIPELINE_STEPS = 6


class EffectError(Exception):
    """Lỗi xảy ra khi giải mã ảnh hoặc chạy Effect Pipeline."""


# ------------------------------------------------------------------ Helpers nền tảng
def load_bgr(data: bytes) -> np.ndarray:
    """Giải mã byte ảnh, xoay theo EXIF và giới hạn cạnh dài nhất MAX_SIDE."""
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > 25_000_000:
            raise EffectError("Kích thước ảnh quá lớn.")
        oriented = ImageOps.exif_transpose(im).convert("RGB")
        try:
            oriented.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
            return cv2.cvtColor(np.asarray(oriented), cv2.COLOR_RGB2BGR)
        finally:
            if oriented is not im:
                oriented.close()


def encode_png(bgr: np.ndarray) -> bytes:
    """Mã hóa mảng BGR sang PNG sạch EXIF/GPS."""
    ok, buf = cv2.imencode(".png", bgr)
    if not ok:
        raise EffectError("Không thể mã hóa ảnh PNG.")
    return buf.tobytes()


def blend_intensity(base: np.ndarray, effected: np.ndarray, intensity: float) -> np.ndarray:
    """Trộn ảnh gốc và ảnh đã xử lý theo cường độ ``intensity`` trong đoạn [0.0, 1.0]."""
    alpha = max(0.0, min(1.0, float(intensity)))
    if alpha <= 0.0:
        return base
    if alpha >= 1.0:
        return effected
    return cv2.addWeighted(effected, alpha, base, 1.0 - alpha, 0.0)


def _rng(img: np.ndarray, salt: str) -> np.random.Generator:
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


def _vignette_img(img: np.ndarray, strength: float) -> np.ndarray:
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
    rng = _rng(img, salt)
    h, w = f.shape[:2]
    g = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 0.7)
    return np.clip(f + g[..., None] * amount, 0, 1)


def _radial(h: int, w: int, cx: float = 0.5, cy: float = 0.45, r: float = 0.6) -> np.ndarray:
    y, x = np.ogrid[:h, :w]
    d = np.sqrt(((x / w - cx) / r) ** 2 + ((y / h - cy) / r) ** 2)
    return np.clip(1 - d, 0, 1).astype(np.float32)


def _bloom_f(f: np.ndarray, threshold: float = 0.75, amount: float = 0.5) -> np.ndarray:
    bright = np.clip((f - threshold) / (1 - threshold), 0, 1)
    sigma = max(f.shape[:2]) / 60.0
    return np.clip(f + cv2.GaussianBlur(bright, (0, 0), sigma) * amount, 0, 1)


def _heart_mask(size: int) -> np.ndarray:
    t = np.linspace(-1.5, 1.5, size)
    x, y = np.meshgrid(t, -t)
    m = (x ** 2 + y ** 2 - 1) ** 3 - x ** 2 * y ** 3 <= 0
    return m.astype(np.float32)


def _stamp(img: np.ndarray, mask: np.ndarray, cx: int, cy: int, color, alpha: float) -> None:
    h, w = img.shape[:2]
    s = mask.shape[0]
    x0, y0 = cx - s // 2, cy - s // 2
    xs, ys = max(0, x0), max(0, y0)
    xe, ye = min(w, x0 + s), min(h, y0 + s)
    if xs >= xe or ys >= ye:
        return
    m = mask[ys - y0:ye - y0, xs - x0:xe - x0][..., None] * alpha
    region = img[ys:ye, xs:xe].astype(np.float32)
    img[ys:ye, xs:xe] = (region * (1 - m) + np.array(color, np.float32) * m).astype(np.uint8)


def _sparkle(img: np.ndarray, cx: int, cy: int, r: int, color) -> None:
    cv2.line(img, (cx - r, cy), (cx + r, cy), color, max(1, r // 6), cv2.LINE_AA)
    cv2.line(img, (cx, cy - r), (cx, cy + r), color, max(1, r // 6), cv2.LINE_AA)
    cv2.circle(img, (cx, cy), max(1, r // 4), (255, 255, 255), -1, cv2.LINE_AA)


def _hearts(img: np.ndarray, rng, count: int, palette, min_frac: float, max_frac: float, alpha: float) -> None:
    h, w = img.shape[:2]
    short = min(h, w)
    for _ in range(count):
        s = int(short * rng.uniform(min_frac, max_frac))
        side = rng.integers(4)
        cx = int(rng.uniform(0, w)) if side < 2 else int(rng.choice([rng.uniform(0, w * 0.22), rng.uniform(w * 0.78, w)]))
        cy = int(rng.choice([rng.uniform(0, h * 0.2), rng.uniform(h * 0.8, h)])) if side < 2 else int(rng.uniform(0, h))
        color = palette[rng.integers(len(palette))]
        _stamp(img, _heart_mask(max(8, s)), cx, cy, color, alpha)


def _off_centre(rng, w: int, h: int, top_only: bool = False) -> tuple[int, int]:
    x = rng.choice([rng.uniform(0, w * 0.28), rng.uniform(w * 0.72, w)])
    y = rng.uniform(0, h * 0.35) if top_only else rng.uniform(0, h)
    return int(x), int(y)


# ------------------------------------------------------------------ 1. Hiệu ứng nghệ thuật & ánh sáng
def fx_watercolor(img: np.ndarray) -> np.ndarray:
    """Tranh màu nước: làm mịn giữ cạnh, viền mực Canny, tăng bão hòa và vân giấy."""
    smooth = cv2.bilateralFilter(img, 9, 60, 60)
    styl = cv2.stylization(smooth, sigma_s=60, sigma_r=0.45)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(cv2.GaussianBlur(gray, (5, 5), 0), 60, 140)
    edges = cv2.GaussianBlur(edges, (0, 0), 1.5).astype(np.float32) / 255.0
    out = styl.astype(np.float32) * (1 - 0.25 * edges[..., None])
    hsv = cv2.cvtColor(np.clip(out, 0, 255).astype(np.uint8), cv2.COLOR_BGR2HSV).astype(np.float32)
    hsv[..., 1] *= 1.15
    out = cv2.cvtColor(np.clip(hsv, 0, 255).astype(np.uint8), cv2.COLOR_HSV2BGR).astype(np.float32)
    rng = _rng(img, "paper")
    noise = cv2.GaussianBlur(rng.normal(0, 1, img.shape[:2]).astype(np.float32), (0, 0), 1.2)
    out += noise[..., None] * 6.0
    out = out * 0.92 + 255.0 * 0.08
    return np.clip(out, 0, 255).astype(np.uint8)


def fx_golden_hour(img: np.ndarray) -> np.ndarray:
    """Nắng hoàng hôn: ánh sáng xiên từ góc trên phải kết hợp bloom dịu và vignette."""
    f = img.astype(np.float32)
    b, g, r = cv2.split(f)
    out = cv2.merge([b * 0.82, g * 1.04 + 8, r * 1.12 + 18])
    h, w = img.shape[:2]
    y, x = np.ogrid[:h, :w]
    glow = np.exp(-(((x - w * 0.78) / (w * 0.6)) ** 2 + ((y - h * 0.12) / (h * 0.55)) ** 2))
    out += glow[..., None] * np.array([10, 70, 120], np.float32)
    out = np.clip(out, 0, 255).astype(np.uint8)
    blur = cv2.GaussianBlur(out, (0, 0), 12)
    out = cv2.addWeighted(out, 0.82, _screen(out, blur), 0.18, 0)
    return _vignette_img(out, 0.55)


def fx_blue_hour(img: np.ndarray) -> np.ndarray:
    """Giờ xanh chạng vạng: tông xanh mát kết hợp làm tối nhẹ bốn góc."""
    f = _f(img) * np.array([1.18, 1.02, 0.85], np.float32) + 0.015
    return _vignette_img(_u8(np.clip(f, 0, 1)), 0.35)


def fx_pixel_blocks(img: np.ndarray) -> np.ndarray:
    """Khối pixel 3D (Voxel/Minecraft): giảm độ phân giải theo ô và tạo cạnh nổi khối."""
    h, w = img.shape[:2]
    block = max(8, min(h, w) // 48)
    small = cv2.resize(img, (max(1, w // block), max(1, h // block)), interpolation=cv2.INTER_AREA)
    small = (small // 32) * 32 + 16
    out = cv2.resize(small, (w, h), interpolation=cv2.INTER_NEAREST)
    yy, xx = np.mgrid[:h, :w]
    bx, by = xx % block, yy % block
    light = (bx < 2) | (by < 2)
    dark = (bx >= block - 2) | (by >= block - 2)
    o = out.astype(np.int16)
    o[light] += 28
    o[dark] -= 34
    return np.clip(o, 0, 255).astype(np.uint8)


def fx_cartoon(img: np.ndarray) -> np.ndarray:
    """Hoạt hình 3D: làm mịn 4 lớp bilateral, gom màu K-means 10 cụm và viền nét mực."""
    color = img
    for _ in range(4):
        color = cv2.bilateralFilter(color, 9, 40, 9)
    data = color.reshape(-1, 3).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 12, 1.0)
    cv2.setRNGSeed(7)
    _, _, centers = cv2.kmeans(data[::4], 10, None, criteria, 2, cv2.KMEANS_PP_CENTERS)
    centers = np.clip(centers * np.array([1.05, 1.08, 1.12]) + 6, 0, 255)
    d = ((data[:, None, :] - centers[None]) ** 2).sum(-1)
    quant = centers[d.argmin(1)].reshape(img.shape).astype(np.uint8)
    gray = cv2.medianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), 7)
    edges = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 15, 7)
    return cv2.bitwise_and(quant, quant, mask=edges)


def fx_disco(img: np.ndarray) -> np.ndarray:
    """Ánh sáng tiệc Disco: đốm bokeh nhiều màu, tia sáng quét hai bên và hòa trộn screen."""
    rng = _rng(img, "disco")
    h, w = img.shape[:2]
    out = (img.astype(np.float32) * 0.62).astype(np.uint8)
    light = np.zeros_like(img)
    palette = [(255, 60, 60), (60, 255, 90), (255, 90, 60), (200, 70, 255), (60, 200, 255), (255, 255, 80)]
    for i in range(34):
        r = int(min(h, w) * rng.uniform(0.015, 0.05))
        pt = _off_centre(rng, w, h) if i % 4 else (int(rng.uniform(0, w)), int(rng.uniform(0, h)))
        spot = np.zeros_like(img)
        cv2.circle(spot, pt, r, palette[rng.integers(len(palette))], -1, cv2.LINE_AA)
        light = cv2.add(light, (spot * (0.85 if i % 4 else 0.35)).astype(np.uint8))
    for _ in range(5):
        left = rng.random() < 0.5
        x0 = int(rng.uniform(0, w * 0.3) if left else rng.uniform(w * 0.7, w))
        x1 = int(rng.uniform(-w * 0.3, w * 0.1) if left else rng.uniform(w * 0.9, w * 1.3))
        pts = np.array([[x0 - 6, 0], [x0 + 6, 0], [x1 + 60, h], [x1 - 60, h]], np.int32)
        beam = np.zeros_like(img)
        cv2.fillPoly(beam, [pts], palette[rng.integers(len(palette))], cv2.LINE_AA)
        light = cv2.add(light, (beam * 0.22).astype(np.uint8))
    light = cv2.GaussianBlur(light, (0, 0), max(1.0, min(h, w) / 140))
    out = _screen(out, light)
    return cv2.addWeighted(out, 0.9, img, 0.1, 0)


def fx_underwater(img: np.ndarray) -> np.ndarray:
    """Dưới nước: khúc xạ gợn sóng, tia sáng caustic mặt nước và bọt khí."""
    f = img.astype(np.float32)
    b, g, r = cv2.split(f)
    out = cv2.merge([b * 0.95 + 40, g * 0.95 + 22, r * 0.55])
    h, w = img.shape[:2]
    yy, xx = np.mgrid[:h, :w].astype(np.float32)
    amp = min(h, w) / 160.0
    mapx = xx + amp * np.sin(yy / max(1.0, h / 18.0))
    mapy = yy + amp * np.cos(xx / max(1.0, w / 14.0))
    out = cv2.remap(
        np.clip(out, 0, 255).astype(np.uint8),
        mapx,
        mapy,
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REFLECT,
    )
    rng = _rng(img, "water")
    caustic = np.zeros((h, w), np.float32)
    for _ in range(7):
        fx, fy, ph = rng.uniform(4, 11), rng.uniform(4, 11), rng.uniform(0, 6.28)
        caustic += np.sin(xx / w * fx * 6.28 + ph) * np.sin(yy / h * fy * 6.28 + ph * 1.3)
    caustic = np.clip(caustic / 7.0, 0, 1) ** 3
    caustic *= np.clip(1.2 - yy / h, 0, 1)
    out = np.clip(out + caustic[..., None] * np.array([90, 110, 60], np.float32), 0, 255).astype(np.uint8)
    for _ in range(18):
        rad = max(1, int(min(h, w) * rng.uniform(0.006, 0.02)))
        cv2.circle(out, (int(rng.uniform(0, w)), int(rng.uniform(0, h))), rad, (235, 240, 220), 1, cv2.LINE_AA)
    return _vignette_img(cv2.GaussianBlur(out, (3, 3), 0), 0.7)


def fx_fireworks(img: np.ndarray) -> np.ndarray:
    """Pháo hoa đêm: chùm tia pháo hoa tỏa sáng ở phần trên và ánh màu hắt lên chủ thể."""
    rng = _rng(img, "fireworks")
    h, w = img.shape[:2]
    out = (img.astype(np.float32) * 0.6).astype(np.uint8)
    light = np.zeros_like(img)
    palette = [(80, 80, 255), (80, 220, 255), (255, 120, 80), (120, 255, 140), (255, 120, 255), (90, 255, 255)]
    for _ in range(5):
        cx, cy = _off_centre(rng, w, h, top_only=True)
        radius = min(h, w) * rng.uniform(0.07, 0.13)
        col = palette[rng.integers(len(palette))]
        for k in range(48):
            a = k / 48.0 * 6.283 + rng.uniform(-0.05, 0.05)
            rr = radius * rng.uniform(0.7, 1.0)
            x1, y1 = int(cx + math.cos(a) * rr), int(cy + math.sin(a) * rr)
            cv2.line(light, (cx, cy), (x1, y1), col, 2, cv2.LINE_AA)
            cv2.circle(light, (x1, y1), 3, (255, 255, 255), -1, cv2.LINE_AA)
    glow = cv2.GaussianBlur(light, (0, 0), max(1.0, min(h, w) / 90))
    out = _screen(out, cv2.add(light, glow))
    tint = cv2.GaussianBlur(glow, (0, 0), max(1.0, min(h, w) / 12))
    return _screen(out, (tint * 0.6).astype(np.uint8))


def fx_cutesy(img: np.ndarray) -> np.ndarray:
    """Phong cách pastel dễ thương với trái tim và lấp lánh ở viền khung."""
    f = img.astype(np.float32)
    pastel = np.clip(f * 0.85 + np.array([235, 215, 250], np.float32) * 0.15, 0, 255).astype(np.uint8)
    out = cv2.addWeighted(pastel, 0.85, cv2.GaussianBlur(pastel, (0, 0), 6), 0.15, 8)
    rng = _rng(img, "cutesy")
    _hearts(out, rng, 14, [(203, 170, 255), (180, 140, 255), (230, 200, 255)], 0.04, 0.08, 0.85)
    h, w = img.shape[:2]
    for _ in range(22):
        _sparkle(out, int(rng.uniform(0, w)), int(rng.uniform(0, h)), max(2, int(min(h, w) * rng.uniform(0.008, 0.02))), (255, 240, 255))
    return out


def fx_sweet_hearts(img: np.ndarray) -> np.ndarray:
    """Trái tim tím hồng lấp lánh quanh viền ảnh."""
    out = img.copy()
    rng = _rng(img, "sweet")
    _hearts(out, rng, 22, [(193, 182, 255), (180, 105, 255), (203, 192, 255), (147, 112, 219)], 0.025, 0.06, 0.8)
    h, w = img.shape[:2]
    for _ in range(16):
        _sparkle(out, int(rng.uniform(0, w)), int(rng.uniform(0, h)), max(2, int(min(h, w) * 0.012)), (230, 220, 255))
    return out


def fx_love_bug(img: np.ndarray) -> np.ndarray:
    """Tông ấm lãng mạn kèm trái tim đỏ hồng hai cỡ quanh viền."""
    f = img.astype(np.float32)
    warm = np.clip(f * np.array([0.95, 0.97, 1.06], np.float32) + np.array([4, 2, 10], np.float32), 0, 255).astype(np.uint8)
    rng = _rng(img, "lovebug")
    _hearts(warm, rng, 10, [(60, 40, 230), (90, 70, 255), (120, 100, 255)], 0.05, 0.1, 0.9)
    _hearts(warm, rng, 20, [(170, 150, 255)], 0.015, 0.03, 0.75)
    return _vignette_img(warm, 0.25)


def fx_snow_fall(img: np.ndarray) -> np.ndarray:
    """Mùa đông tuyết rơi: tông lạnh, bông tuyết đa kích thước và sương nhẹ phía trên."""
    f = img.astype(np.float32)
    b, g, r = cv2.split(f)
    out = np.clip(cv2.merge([b * 1.05 + 14, g * 1.0 + 6, r * 0.93]), 0, 255).astype(np.uint8)
    h, w = img.shape[:2]
    rng = _rng(img, "snow")
    layer = np.zeros((h, w), np.float32)
    short = min(h, w)
    for _ in range(int(380 * (h * w) / 1_000_000) + 120):
        rad = max(1, int(short * rng.uniform(0.002, 0.009)))
        cv2.circle(layer, (int(rng.uniform(0, w)), int(rng.uniform(0, h))), rad, float(rng.uniform(0.5, 1.0)), -1, cv2.LINE_AA)
    blur = cv2.GaussianBlur(layer, (0, 0), 1.2)
    out_f = out.astype(np.float32)
    out_f = out_f * (1 - blur[..., None]) + 250.0 * blur[..., None]
    haze = np.clip(1 - np.arange(h, dtype=np.float32)[:, None] / h, 0, 1) * 0.08
    out_f = out_f * (1 - haze[..., None]) + 235.0 * haze[..., None]
    return np.clip(out_f, 0, 255).astype(np.uint8)


def fx_bw_noir(img: np.ndarray) -> np.ndarray:
    """Đen trắng điện ảnh tương phản cao (CLAHE + S-curve + grain + vignette)."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.4, tileGridSize=(8, 8))
    g = clahe.apply(gray).astype(np.float32) / 255.0
    g = 1 / (1 + np.exp(-(g - 0.5) * 7))
    g = (g - g.min()) / max(1e-6, g.max() - g.min())
    rng = _rng(img, "noir")
    g = g * 255 + cv2.GaussianBlur(rng.normal(0, 1, g.shape).astype(np.float32), (0, 0), 0.6) * 6
    out = cv2.cvtColor(np.clip(g, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)
    return _vignette_img(out, 0.8)


def fx_pencil_sketch(img: np.ndarray) -> np.ndarray:
    """Tranh chì than trên giấy ấm."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    inv = 255 - gray
    blur = cv2.GaussianBlur(inv, (0, 0), max(2.0, min(img.shape[:2]) / 120.0))
    sketch = cv2.divide(gray, 255 - blur, scale=256)
    sketch = cv2.normalize(sketch, None, 0, 255, cv2.NORM_MINMAX).astype(np.float32)
    sketch = 255 - (255 - sketch) * 1.35
    rng = _rng(img, "paper")
    paper = cv2.GaussianBlur(rng.normal(0, 1, sketch.shape).astype(np.float32), (0, 0), 1.0) * 5
    out = np.clip(sketch + paper, 0, 255).astype(np.uint8)
    out_f = cv2.cvtColor(out, cv2.COLOR_GRAY2BGR).astype(np.float32) * np.array([0.93, 0.97, 1.0], np.float32)
    return np.clip(out_f, 0, 255).astype(np.uint8)


def fx_neon_glow(img: np.ndarray) -> np.ndarray:
    """Đường viền Neon phát sáng hồng-cyan trên nền tối."""
    h, w = img.shape[:2]
    gray = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    edges = cv2.Canny(gray, 50, 130)
    edges = cv2.dilate(edges, np.ones((2, 2), np.uint8)).astype(np.float32) / 255.0
    yy, xx = np.mgrid[:h, :w].astype(np.float32)
    t = (xx / w + yy / h) / 2.0
    color = np.stack([255 * t + 200 * (1 - t), 230 * t + 40 * (1 - t), 40 * t + 255 * (1 - t)], -1)
    lines = (color * edges[..., None]).astype(np.uint8)
    glow = cv2.GaussianBlur(lines, (0, 0), max(1.0, min(h, w) / 120.0))
    base = (img.astype(np.float32) * 0.22).astype(np.uint8)
    return _screen(_screen(base, cv2.convertScaleAbs(glow, alpha=2.2)), lines)


def fx_film_vintage(img: np.ndarray) -> np.ndarray:
    """Phim 35mm cổ điển: nâng điểm đen, vệt lọt sáng góc trái, hạt phim và vignette."""
    f = 0.08 + _f(img) * 0.86
    b, g, r = cv2.split(f)
    r = np.clip(r * 1.06 + 0.02, 0, 1)
    b = np.clip(b * 0.9 + 0.04, 0, 1)
    out = cv2.merge([b, g, r]) * 255.0
    h, w = img.shape[:2]
    y, x = np.ogrid[:h, :w]
    leak = np.exp(-(((x - w * 0.02) / (w * 0.35)) ** 2 + ((y - h * 0.15) / (h * 0.5)) ** 2))
    out += leak[..., None] * np.array([10, 60, 150], np.float32)
    rng = _rng(img, "film")
    grain = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 0.7)
    out += grain[..., None] * 9.0
    return _vignette_img(np.clip(out, 0, 255).astype(np.uint8), 0.45)


# ------------------------------------------------------------------ 2. Các lớp hiệu ứng thành phần (Pipeline layers)
def fx_soft_blur(img: np.ndarray) -> np.ndarray:
    """Làm mềm dịu kiểu Dreamy Soft-Focus (pha trộn Gaussian Blur)."""
    blur = cv2.GaussianBlur(img, (0, 0), max(2.0, min(img.shape[:2]) / 80.0))
    return cv2.addWeighted(img, 0.55, blur, 0.45, 0)


def fx_bloom_glow(img: np.ndarray) -> np.ndarray:
    """Tạo quầng sáng nổi bật quanh các vùng highlight."""
    return _u8(_bloom_f(_f(img), threshold=0.68, amount=0.55))


def fx_film_grain(img: np.ndarray) -> np.ndarray:
    """Phủ lớp hạt nhiễu phim 35mm mịn."""
    return _u8(_grain(img, _f(img), "layer_grain", 0.045))


def fx_vignette(img: np.ndarray) -> np.ndarray:
    """Làm tối bốn góc ống kính."""
    return _vignette_img(img, 0.65)


def fx_light_leak(img: np.ndarray) -> np.ndarray:
    """Hiệu ứng vệt sáng cam đỏ lọt vào buồng phim."""
    h, w = img.shape[:2]
    y, x = np.ogrid[:h, :w]
    leak = np.exp(-(((x - w * 0.92) / (w * 0.32)) ** 2 + ((y - h * 0.18) / (h * 0.48)) ** 2))
    out = img.astype(np.float32) + leak[..., None] * np.array([15, 75, 195], np.float32)
    return np.clip(out, 0, 255).astype(np.uint8)


def fx_chromatic(img: np.ndarray) -> np.ndarray:
    """Lệch kênh màu RGB nhẹ ở viền (Chromatic Aberration)."""
    h, w = img.shape[:2]
    shift = max(2, w // 220)
    b, g, r = cv2.split(img)
    r = np.roll(r, -shift, axis=1)
    b = np.roll(b, shift, axis=1)
    return cv2.merge([b, g, r])


def fx_date_stamp(img: np.ndarray, text: str | None = None) -> np.ndarray:
    """In dấu ngày tháng LED màu cam ở góc dưới bên phải."""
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


_FONTS_DIR = Path(__file__).resolve().parents[1] / "fonts"
_WEEKDAY_NAMES_VI = (
    "THỨ HAI",
    "THỨ BA",
    "THỨ TƯ",
    "THỨ NĂM",
    "THỨ SÁU",
    "THỨ BẢY",
    "CHỦ NHẬT",
)


def _load_condensed_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for fname in ("Anton-Regular.ttf", "Oswald.ttf", "Roboto-Bold.ttf"):
        fpath = _FONTS_DIR / fname
        if fpath.is_file():
            try:
                return ImageFont.truetype(str(fpath), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def fx_weekday_depth(img: np.ndarray, label: str | None = None) -> np.ndarray:
    """Chèn chữ thứ tiếng Việt cỡ lớn phía sau chủ thể bằng OpenCV GrabCut + Pillow (không cần AI)."""
    h, w = img.shape[:2]
    if label is None:
        now = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=7)))
        label = _WEEKDAY_NAMES_VI[now.weekday()]

    # Tìm cỡ chữ lớn nhất vừa ~88% chiều rộng ảnh, đặt cao ở phần trên giống bìa tạp chí
    target_w = w * 0.88
    max_h = h * 0.28
    lo, hi = 18, max(24, int(w * 0.45))
    best_size = lo
    probe_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    while lo <= hi:
        mid = (lo + hi) // 2
        fnt = _load_condensed_font(mid)
        bb = probe_draw.textbbox((0, 0), label, font=fnt)
        tw, th = bb[2] - bb[0], bb[3] - bb[1]
        if tw <= target_w and th <= max_h:
            best_size = mid
            lo = mid + 1
        else:
            hi = mid - 1

    font = _load_condensed_font(best_size)
    bb = probe_draw.textbbox((0, 0), label, font=font)
    tw, th = bb[2] - bb[0], bb[3] - bb[1]
    tx = int((w - tw) / 2 - bb[0])
    ty = max(int(h * 0.03), int(h * 0.05 - bb[1]))

    # Tách chủ thể tiền cảnh trước để tự động neo vị trí chữ ngay sau đỉnh vật thể chính
    scale = min(1.0, 320.0 / max(h, w))
    sw, sh = max(32, int(w * scale)), max(32, int(h * scale))
    small = cv2.resize(img, (sw, sh), interpolation=cv2.INTER_AREA)
    gray_s = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    lab_s = cv2.cvtColor(small, cv2.COLOR_BGR2LAB).astype(np.float32)

    # Chỉ lấy mẫu nền từ dải trên cùng (trời / tường trên) để không cắt nhầm tiền cảnh 2 bên
    top_strip = lab_s[: max(2, int(sh * 0.12)), :, :]
    top_med = np.median(top_strip.reshape(-1, 3), axis=0)
    col_top_med = np.median(top_strip, axis=0)
    lab_diff_col = np.linalg.norm(lab_s - col_top_med[None, :, :], axis=2)
    lab_diff_global = np.linalg.norm(lab_s - top_med, axis=2)
    lab_diff = np.minimum(lab_diff_col, lab_diff_global)

    edges = cv2.Canny(gray_s, 45, 135)
    edge_band = cv2.dilate(edges, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)), iterations=1)

    mask = np.full((sh, sw), cv2.GC_PR_BGD, np.uint8)
    mask[: max(2, int(sh * 0.06)), :] = cv2.GC_BGD

    has_face = False
    try:
        cas = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
        if not cas.empty():
            faces = cas.detectMultiScale(gray_s, 1.1, 4, minSize=(max(16, sw // 10), max(16, sh // 10)))
            if len(faces) > 0:
                fx, fy, fw, fh = [int(v) for v in max(faces, key=lambda f: int(f[2]) * int(f[3]))]
                has_face = True
                mask[max(0, fy) : min(sh, fy + fh), max(0, fx) : min(sw, fx + fw)] = cv2.GC_FGD
                mask[max(0, fy + fh // 2) : sh, max(0, fx - fw // 2) : min(sw, fx + int(fw * 1.5))] = cv2.GC_PR_FGD
    except Exception:
        has_face = False

    if not has_face:
        upper_flat = np.zeros((sh, sw), dtype=bool)
        upper_flat[: int(sh * 0.30), :] = True
        upper_flat &= (lab_diff < 16.0) & (edge_band == 0)
        mask[upper_flat] = cv2.GC_BGD

        fg_cand = np.zeros((sh, sw), dtype=bool)
        fg_cand[int(sh * 0.35) :, :] = (lab_diff[int(sh * 0.35) :, :] >= 16.0) | (edge_band[int(sh * 0.35) :, :] > 0)
        fg_cand[int(sh * 0.72) :, :] = True
        if int(np.count_nonzero(fg_cand)) >= int(sw * sh * 0.04):
            mask[fg_cand] = cv2.GC_PR_FGD
        else:
            mask[int(sh * 0.42) :, int(sw * 0.15) : int(sw * 0.85)] = cv2.GC_PR_FGD

    bg_model = np.zeros((1, 65), np.float64)
    fg_model = np.zeros((1, 65), np.float64)
    fg_full: np.ndarray | None = None
    try:
        cv2.grabCut(small, mask, None, bg_model, fg_model, 5, cv2.GC_INIT_WITH_MASK)
        fg_bin = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
        k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg_bin = cv2.morphologyEx(fg_bin, cv2.MORPH_OPEN, k_open)
        fg_bin = cv2.morphologyEx(fg_bin, cv2.MORPH_CLOSE, k_close)

        # Giữ các khối tiền cảnh có chân ở nửa dưới khung hình (hỗ trợ cả vật thể giữa lẫn dải mái nhà/công trình tràn ngang)
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(fg_bin, connectivity=8)
        filtered = np.zeros_like(fg_bin)
        min_area = int(sw * sh * 0.03)
        best_top = sh
        for lbl in range(1, num_labels):
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            top = int(stats[lbl, cv2.CC_STAT_TOP])
            height = int(stats[lbl, cv2.CC_STAT_HEIGHT])
            if area >= min_area and (top + height) >= int(sh * 0.58):
                filtered[labels == lbl] = 255
                if top < best_top:
                    best_top = top
        if int(np.count_nonzero(filtered)) > 0:
            fg_ratio = float(np.count_nonzero(filtered)) / float(filtered.size)
            if 0.05 <= fg_ratio <= 0.78:
                fg_full = cv2.resize(filtered, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
                # Neo vị trí chữ sao cho đỉnh vật thể chính (obj_top) chèn lên 1/3 dưới của chữ
                obj_top_px = int(round(best_top / float(max(1, sh)) * h))
                anchored_y = int(round(obj_top_px - th * 0.62)) - bb[1]
                ty = max(int(h * 0.04) - bb[1], min(int(h * 0.36) - bb[1], anchored_y))
    except Exception:
        fg_full = None

    # Vẽ bóng mờ nhẹ + chữ trắng sắc nét lên lớp RGBA tại vị trí đã neo
    shadow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    s_draw = ImageDraw.Draw(shadow_layer)
    s_off = max(2, w // 180)
    s_draw.text((tx + s_off, ty + s_off), label, font=font, fill=(0, 0, 0, 120))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(2.0, w / 160.0)))

    text_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    t_draw = ImageDraw.Draw(text_layer)
    t_draw.text((tx, ty), label, font=font, fill=(255, 255, 255, 244))
    overlay = Image.alpha_composite(shadow_layer, text_layer)

    rgb = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    base_rgba = Image.fromarray(rgb).convert("RGBA")
    bg_with_text = np.array(Image.alpha_composite(base_rgba, overlay).convert("RGB"), dtype=np.float32)

    fg_alpha = None
    if fg_full is not None:
        txt_bin = np.array(text_layer.split()[3], dtype=np.uint8) > 32
        txt_area = int(np.count_nonzero(txt_bin))
        overlap_ratio = (
            float(np.count_nonzero((fg_full > 128) & txt_bin)) / float(txt_area)
            if txt_area > 0
            else 0.0
        )
        if overlap_ratio <= 0.42:
            fg_smooth = cv2.GaussianBlur(fg_full, (0, 0), max(0.8, w / 640.0))
            fg_alpha = (fg_smooth / 255.0)[..., None]

    if fg_alpha is not None:
        out_rgb = rgb.astype(np.float32) * fg_alpha + bg_with_text * (1.0 - fg_alpha)
    else:
        out_rgb = bg_with_text
    return cv2.cvtColor(np.clip(out_rgb, 0, 255).astype(np.uint8), cv2.COLOR_RGB2BGR)


# ------------------------------------------------------------------ 3. Các thuật toán DigiCam
def cam_disposable(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    h, w = f.shape[:2]
    f = f * np.array([0.88, 1.0, 1.1], np.float32) + np.array([0.0, 0.02, 0.04], np.float32)
    f = np.clip(f + _radial(h, w, r=0.55)[..., None] * 0.18, 0, 1)
    f = _contrast(_sat(f, 1.15), 1.12)
    f = _grain(img, f, "disposable", 0.045)
    return fx_date_stamp(_vignette_img(_u8(f), 0.9))


def cam_ccd(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    f = f * np.array([1.08, 1.03, 0.92], np.float32) + np.array([0.03, 0.02, 0.0], np.float32)
    f = _bloom_f(_contrast(f, 1.1), 0.7, 0.55)
    blur = cv2.GaussianBlur(f, (0, 0), 1.2)
    f = np.clip(f * 1.5 - blur * 0.5, 0, 1)
    rng = _rng(img, "ccd")
    f = np.clip(f + rng.normal(0, 0.015, f.shape).astype(np.float32), 0, 1)
    return _u8(f)


def cam_digicam(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    h, w = f.shape[:2]
    f = _sat(f, 1.35) * np.array([1.04, 0.97, 1.05], np.float32)
    f = np.clip(f + _radial(h, w, r=0.5)[..., None] * 0.12, 0, 1)
    blur = cv2.GaussianBlur(f, (0, 0), 1.5)
    f = _contrast(np.clip(f * 1.6 - blur * 0.6, 0, 1), 1.1)
    return fx_date_stamp(_vignette_img(_u8(f), 0.35))


def cam_retro70(img: np.ndarray) -> np.ndarray:
    f = 0.07 + _contrast(_f(img), 0.85) * 0.85
    b, g, r = cv2.split(f)
    r = np.clip(r * 1.1 + 0.03, 0, 1)
    g = np.clip(g * 1.0 + 0.02, 0, 1)
    b = np.clip(b * 0.78, 0, 1)
    f = _sat(cv2.merge([b, g, r]), 0.85)
    return _vignette_img(_u8(_grain(img, f, "70s", 0.03)), 0.5)


def cam_polaroid(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    shadow = np.clip(1 - f.mean(axis=2, keepdims=True) * 1.6, 0, 1)
    f = f + shadow * np.array([0.06, 0.04, -0.01], np.float32)
    f = 0.06 + f * 0.88
    f = f * np.array([0.94, 1.0, 1.04], np.float32)
    return _vignette_img(_u8(_sat(_contrast(f, 0.92), 0.9)), 0.35)


def cam_film_warm(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    f = f * np.array([0.85, 1.0, 1.1], np.float32) + np.array([0.0, 0.03, 0.05], np.float32)
    f = 0.04 + _contrast(_sat(f, 1.1), 1.05) * 0.93
    return _vignette_img(_u8(_grain(img, f, "warmfilm", 0.035)), 0.4)


def cam_film_green(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    shadow = np.clip(1 - f.mean(axis=2, keepdims=True) * 1.8, 0, 1)
    f = f + shadow * np.array([0.0, 0.05, -0.01], np.float32)
    f = 0.05 + _sat(f, 0.85) * 0.9
    f = f * np.array([1.0, 1.02, 0.95], np.float32)
    return _vignette_img(_u8(_grain(img, f, "greenfilm", 0.035)), 0.4)


def cam_cinematic(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    lum = f.mean(axis=2, keepdims=True)
    teal = np.array([0.55, 0.42, 0.1], np.float32)
    orange = np.array([0.15, 0.45, 0.85], np.float32)
    tint = teal * (1 - lum) + orange * lum
    f = _contrast(f * 0.8 + tint * 0.2, 1.15)
    out = _vignette_img(_u8(_sat(f, 1.05)), 0.5)
    h = out.shape[0]
    bar = int(h * 0.07)
    if bar > 0:
        out[:bar] = 0
        out[h - bar:] = 0
    return out


def cam_sepia(img: np.ndarray) -> np.ndarray:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    gray = 0.08 + _contrast(gray, 0.95) * 0.86
    f = np.stack([gray * 0.72, gray * 0.88, gray * 1.05], -1)
    return _vignette_img(_u8(_grain(img, np.clip(f, 0, 1), "sepia", 0.04)), 0.7)


def cam_vhs(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    h, w = f.shape[:2]
    shift = max(2, w // 160)
    b, g, r = cv2.split(f)
    r = np.roll(r, -shift, axis=1)
    b = np.roll(b, shift, axis=1)
    f = cv2.GaussianBlur(cv2.merge([b, g, r]), (0, 0), 0.9)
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
    cv2.putText(out, "PLAY >", (int(w * 0.05), int(h * 0.09)), cv2.FONT_HERSHEY_SIMPLEX, scale, (255, 255, 255), max(1, int(scale * 2)), cv2.LINE_AA)
    return out


def cam_lomo(img: np.ndarray) -> np.ndarray:
    f = _contrast(_sat(_f(img), 1.45), 1.25) * np.array([0.95, 1.0, 1.05], np.float32)
    return _vignette_img(_u8(f), 1.4)


def cam_cross(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    b, g, r = cv2.split(f)
    r = np.clip(1 / (1 + np.exp(-(r - 0.5) * 6)), 0, 1)
    g = np.clip(g * 1.08 + 0.03, 0, 1)
    b = np.clip(b * 0.7 + 0.12, 0, 1)
    return _vignette_img(_u8(_sat(cv2.merge([b, g, r]), 1.2)), 0.45)


def cam_pastel(img: np.ndarray) -> np.ndarray:
    f = 0.12 + _sat(_contrast(_f(img), 0.8), 0.75) * 0.88
    f = f * np.array([1.03, 0.98, 1.05], np.float32)
    return _u8(_bloom_f(f, 0.8, 0.25))


def cam_matte(img: np.ndarray) -> np.ndarray:
    f = 0.1 + _sat(_contrast(_f(img), 0.88), 0.88) * 0.84
    return _u8(f)


def cam_bright(img: np.ndarray) -> np.ndarray:
    f = np.power(np.clip(_f(img), 0, 1), 0.78)
    f = _sat(f, 1.05) * np.array([1.03, 1.0, 0.98], np.float32)
    return _u8(_contrast(f, 0.95, 0.6))


def cam_moody(img: np.ndarray) -> np.ndarray:
    f = np.power(np.clip(_f(img), 0, 1), 1.25)
    shadow = np.clip(1 - f.mean(axis=2, keepdims=True) * 2, 0, 1)
    f = f + shadow * np.array([0.04, 0.03, -0.01], np.float32)
    return _vignette_img(_u8(_sat(_contrast(f, 1.08), 0.72)), 0.8)


def cam_infrared(img: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV).astype(np.float32)
    hue = hsv[..., 0]
    green = ((hue > 25) & (hue < 95)).astype(np.float32)
    green = cv2.GaussianBlur(green, (0, 0), 2)
    hsv[..., 0] = (hue * (1 - green) + 165 * green) % 180
    hsv[..., 1] = np.clip(hsv[..., 1] * (1 + 0.35 * green), 0, 255)
    out = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)
    return _u8(_contrast(_f(out), 1.08))


def cam_nightflash(img: np.ndarray) -> np.ndarray:
    f = _f(img)
    h, w = f.shape[:2]
    spot = _radial(h, w, cy=0.42, r=0.62)[..., None]
    f = f * (0.35 + 0.85 * spot) + spot * 0.08
    f = f * np.array([1.06, 1.0, 0.95], np.float32)
    f = _contrast(_sat(f, 1.1), 1.18)
    return _u8(_grain(img, f, "night", 0.03))


# ------------------------------------------------------------------ 4. Registry & Effect Pipeline
EFFECT_HANDLERS = {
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
    "fx_film_vintage": fx_film_vintage,
    "fx_bw_noir": fx_bw_noir,
    "fx_pencil_sketch": fx_pencil_sketch,
    "fx_neon_glow": fx_neon_glow,
    "fx_golden_hour": fx_golden_hour,
    "fx_blue_hour": fx_blue_hour,
    "fx_watercolor": fx_watercolor,
    "fx_pixel_blocks": fx_pixel_blocks,
    "fx_cartoon": fx_cartoon,
    "fx_disco": fx_disco,
    "fx_underwater": fx_underwater,
    "fx_fireworks": fx_fireworks,
    "fx_cutesy": fx_cutesy,
    "fx_sweet_hearts": fx_sweet_hearts,
    "fx_love_bug": fx_love_bug,
    "fx_snow_fall": fx_snow_fall,
    "fx_soft_blur": fx_soft_blur,
    "fx_bloom_glow": fx_bloom_glow,
    "fx_film_grain": fx_film_grain,
    "fx_vignette": fx_vignette,
    "fx_light_leak": fx_light_leak,
    "fx_chromatic": fx_chromatic,
    "fx_weekday_depth": fx_weekday_depth,
    "fx_date_stamp": fx_date_stamp,
}


def apply_effect_pipeline(
    data: bytes,
    effects: list[dict | str],
    id_to_handler: dict[str, str],
) -> bytes:
    """Chạy chuỗi nhiều hiệu ứng (Effect Pipeline) trên cùng 1 lần giải mã ảnh.

    Mỗi phần tử trong ``effects`` có thể là:
    - Chuỗi ``effect_id`` (cường độ mặc định ``1.0``).
    - Dict ``{"id": "<effect_id>", "intensity": 0.0..1.0}``.
    """
    if not isinstance(effects, list) or not (1 <= len(effects) <= MAX_PIPELINE_STEPS):
        raise EffectError(f"Effect Pipeline cần từ 1 đến {MAX_PIPELINE_STEPS} hiệu ứng.")

    steps: list[tuple[str, float]] = []
    for item in effects:
        if isinstance(item, str):
            eid, intensity = item.strip(), 1.0
        elif isinstance(item, dict):
            eid = str(item.get("id") or item.get("effectId") or "").strip()
            raw_int = item.get("intensity", 1.0)
            if isinstance(raw_int, bool) or not isinstance(raw_int, (int, float)):
                raise EffectError("intensity phải là số thực trong khoảng [0.0, 1.0].")
            intensity = float(raw_int)
        else:
            raise EffectError("Định dạng phần tử trong effects không hợp lệ.")

        fn_name = id_to_handler.get(eid)
        if not fn_name or fn_name not in EFFECT_HANDLERS:
            raise EffectError(f"Hiệu ứng '{eid}' không được hỗ trợ.")
        steps.append((fn_name, max(0.0, min(1.0, intensity))))

    try:
        current = load_bgr(data)
    except EffectError:
        raise
    except Exception as exc:
        raise EffectError("Ảnh đầu vào không hợp lệ.") from exc

    for fn_name, intensity in steps:
        if intensity <= 0.0:
            continue
        effected = EFFECT_HANDLERS[fn_name](current)
        current = blend_intensity(current, effected, intensity)

    return encode_png(current)
