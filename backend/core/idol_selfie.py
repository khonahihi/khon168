"""Idol Selfie compositor dùng Pillow + OpenCV (không dùng AI tạo sinh).

Ghép ảnh cá nhân của người dùng với ảnh idol PNG tách nền sẵn có (như J97 / Jack)
theo phong cách selfie tự nhiên: căn tỷ lệ, cân bằng sáng/ấm nhẹ và đổ bóng tiếp xúc.
"""
from __future__ import annotations

import io
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageFilter, ImageOps

from core.composition import DEFAULT_TEMPLATE_DIR

MAX_OUTPUT_SIDE = 1280


class IdolSelfieError(Exception):
    """Lỗi khi nạp ảnh người dùng hoặc template idol."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


IDOL_SELFIE_PRESETS: dict[str, dict] = {
    "ai_idol_jack": {
        "id": "ai_idol_jack",
        "slug": "ai_idol_jack",
        "name": "Selfie cùng J97 (Jack)",
        "idolName": "J97 (Jack)",
        "style": "selfie",
        "file": "ai_idol_jack.png",
        "thumbnail": "/idol-thumb/ai_idol_jack.png",
        "description": "Ghép selfie tự nhiên cùng J97 (Jack) từ ảnh PNG tách nền, xử lý trực tiếp bằng Pillow/OpenCV.",
        "processing": "idol_selfie",
        "requiresAi": False,
        "colors": ["#FACC15", "#18181B"],
        "side": "right",
        "heightRatio": 0.90,
        "maxWidthRatio": 0.60,
    }
}


def list_idol_selfie_presets(template_dir: Path | None = None) -> list[dict]:
    """Trả về danh sách preset Idol Selfie có file PNG hợp lệ trong thư mục images/."""
    root = Path(template_dir).resolve() if template_dir else DEFAULT_TEMPLATE_DIR
    items: list[dict] = []
    for pid, meta in IDOL_SELFIE_PRESETS.items():
        png_path = root / meta["file"]
        if png_path.is_file():
            items.append({**meta, "available": True})
    return items


def _harmonize_idol_lighting(user_rgb: np.ndarray, idol_rgba: np.ndarray) -> np.ndarray:
    """Cân bằng nhẹ độ sáng và tông màu của ảnh idol theo ảnh nền người dùng để selfie tự nhiên hơn."""
    alpha = idol_rgba[..., 3] > 24
    if int(np.count_nonzero(alpha)) < 32:
        return idol_rgba

    u_mean = user_rgb.reshape(-1, 3).mean(axis=0)
    i_rgb = idol_rgba[..., :3].astype(np.float32)
    i_mean = i_rgb[alpha].mean(axis=0)

    # Giới hạn hệ số điều chỉnh trong [0.85, 1.18] và chỉ pha 25% để giữ nguyên nét mặt tự nhiên
    gain = np.clip(u_mean / np.maximum(i_mean, 12.0), 0.85, 1.18)
    blended_gain = 1.0 + (gain - 1.0) * 0.25
    adjusted = np.clip(i_rgb * blended_gain, 0, 255).astype(np.uint8)

    out = idol_rgba.copy()
    out[..., :3] = adjusted
    return out


def _detect_largest_face(rgb: np.ndarray) -> tuple[int, int, int, int] | None:
    """Phát hiện khuôn mặt lớn nhất bằng OpenCV Haar Cascade để tự động canh chỉnh vị trí selfie."""
    try:
        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        cas = cv2.CascadeClassifier(cascade_path)
        if cas.empty():
            return None
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        min_dim = max(24, int(min(gray.shape[:2]) * 0.08))
        faces = cas.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=4, minSize=(min_dim, min_dim))
        if len(faces) == 0:
            return None
        x, y, w, h = max(faces, key=lambda f: int(f[2]) * int(f[3]))
        return int(x), int(y), int(w), int(h)
    except Exception:
        return None


def render_idol_selfie(
    image_bytes: bytes,
    preset_id: str,
    template_dir: Path | None = None,
) -> bytes:
    """Ghép ảnh cá nhân với ảnh idol PNG tách nền bằng Pillow + OpenCV, tự động canh chỉnh theo khuôn mặt."""
    meta = IDOL_SELFIE_PRESETS.get(preset_id)
    if not meta:
        raise IdolSelfieError(404, "idol_not_found", f"Không tìm thấy mẫu idol '{preset_id}'.")

    root = Path(template_dir).resolve() if template_dir else DEFAULT_TEMPLATE_DIR
    idol_path = (root / meta["file"]).resolve()
    if not idol_path.is_file():
        raise IdolSelfieError(404, "idol_asset_missing", f"Thiếu file ảnh idol '{meta['file']}'.")

    try:
        user_img = Image.open(io.BytesIO(image_bytes))
        user_img = ImageOps.exif_transpose(user_img).convert("RGB")
    except Exception as exc:
        raise IdolSelfieError(400, "invalid_image", "Ảnh cá nhân không hợp lệ.") from exc

    uw, uh = user_img.size
    if max(uw, uh) > MAX_OUTPUT_SIDE:
        scale = MAX_OUTPUT_SIDE / float(max(uw, uh))
        uw, uh = max(64, int(round(uw * scale))), max(64, int(round(uh * scale)))
        user_img = user_img.resize((uw, uh), Image.Resampling.LANCZOS)

    try:
        idol_raw = Image.open(idol_path).convert("RGBA")
    except Exception as exc:
        raise IdolSelfieError(500, "idol_load_failed", "Không thể đọc ảnh idol PNG.") from exc

    bbox = idol_raw.getbbox()
    if bbox:
        idol_raw = idol_raw.crop(bbox)

    user_np = np.array(user_img, dtype=np.uint8)
    user_face = _detect_largest_face(user_np)

    # Tự động chọn bên đặt idol để không đè lên mặt người dùng
    side = str(meta.get("side") or "right")
    if user_face is not None:
        ufx, ufy, ufw, ufh = user_face
        uf_cx = ufx + ufw * 0.5
        if uf_cx > uw * 0.55:
            side = "left"
            idol_raw = ImageOps.mirror(idol_raw)

    iw, ih = idol_raw.size
    idol_face = _detect_largest_face(np.array(idol_raw.convert("RGB"), dtype=np.uint8))

    # Tự động tính tỷ lệ chiều cao theo khuôn mặt người dùng (nếu có)
    target_h = max(32, int(round(uh * float(meta.get("heightRatio", 0.80)))))
    if user_face is not None and idol_face is not None:
        ufx, ufy, ufw, ufh = user_face
        ifx, ify, ifw, ifh = idol_face
        desired_h = int(round(ih * (ufh * 0.88 / float(max(1, ifh)))))
        min_h = int(round(uh * 0.48))
        max_h = int(round(uh * 0.88))
        target_h = max(min_h, min(max_h, desired_h))

    target_w = max(32, int(round(iw * (target_h / float(max(1, ih))))))
    max_w = max(32, int(round(uw * float(meta.get("maxWidthRatio", 0.56)))))

    # Nếu mặt người dùng nằm gần vùng đặt idol, thu gọn thêm nhẹ để tránh che mặt người dùng
    if user_face is not None:
        ufx, ufy, ufw, ufh = user_face
        if side == "right":
            avail_w = max(int(uw * 0.36), int(uw - (ufx + ufw * 0.85)))
            max_w = min(max_w, avail_w)
        else:
            avail_w = max(int(uw * 0.36), int(ufx + ufw * 0.15))
            max_w = min(max_w, avail_w)

    if target_w > max_w:
        ratio = max_w / float(target_w)
        target_w = max_w
        target_h = max(32, int(round(target_h * ratio)))

    idol_resized = idol_raw.resize((target_w, target_h), Image.Resampling.LANCZOS)

    # Làm mịn nhẹ biên alpha 1px và đồng bộ ánh sáng bằng OpenCV/NumPy
    idol_np = np.array(idol_resized, dtype=np.uint8)
    idol_np = _harmonize_idol_lighting(user_np, idol_np)
    alpha_f = cv2.GaussianBlur(idol_np[..., 3].astype(np.float32), (3, 3), 0.6)
    idol_np[..., 3] = np.clip(alpha_f, 0, 255).astype(np.uint8)
    idol_final = Image.fromarray(idol_np, mode="RGBA")

    px = 0 if side == "left" else max(0, uw - target_w)
    py = max(0, uh - target_h)

    # Tạo bóng đổ mềm phía sau để idol hòa vào ảnh selfie tự nhiên
    shadow_alpha = idol_final.split()[3].point(lambda a: int(a * 0.28))
    shadow_layer = Image.new("RGBA", (uw, uh), (0, 0, 0, 0))
    shadow_img = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 255))
    shadow_img.putalpha(shadow_alpha)
    s_off = max(3, uw // 160)
    shadow_layer.paste(shadow_img, (max(0, px - s_off), max(0, py - s_off // 2)))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(4.0, uw / 110.0)))

    canvas = user_img.convert("RGBA")
    canvas = Image.alpha_composite(canvas, shadow_layer)
    idol_layer = Image.new("RGBA", (uw, uh), (0, 0, 0, 0))
    idol_layer.paste(idol_final, (px, py), idol_final)
    canvas = Image.alpha_composite(canvas, idol_layer)

    out_buf = io.BytesIO()
    canvas.convert("RGB").save(out_buf, format="PNG", optimize=True)
    return out_buf.getvalue()
