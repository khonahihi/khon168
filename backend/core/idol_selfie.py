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


def _find_idol_asset(root: Path, filename: str) -> Path | None:
    direct = (root / filename).resolve()
    if direct.is_relative_to(root) and direct.is_file():
        return direct
    for p in root.rglob(Path(filename).name):
        rp = p.resolve()
        if rp.is_relative_to(root) and rp.is_file():
            return rp
    return None


def list_idol_selfie_presets(template_dir: Path | None = None) -> list[dict]:
    """Trả về danh sách preset Idol Selfie có file PNG hợp lệ trong thư mục images/."""
    root = Path(template_dir).resolve() if template_dir else DEFAULT_TEMPLATE_DIR
    items: list[dict] = []
    for pid, meta in IDOL_SELFIE_PRESETS.items():
        if _find_idol_asset(root, meta["file"]) is not None:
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


def _extract_user_foreground_alpha(
    user_bgr: np.ndarray,
    user_face: tuple[int, int, int, int],
) -> np.ndarray | None:
    """Tách nhẹ đầu & vai người dùng quanh vùng mặt để vai người dùng đè tự nhiên lên trước vai idol."""
    h, w = user_bgr.shape[:2]
    ufx, ufy, ufw, ufh = user_face
    scale = min(1.0, 240.0 / max(h, w))
    sw, sh = max(32, int(w * scale)), max(32, int(h * scale))
    small = cv2.resize(user_bgr, (sw, sh), interpolation=cv2.INTER_AREA)

    fx, fy, fw, fh = [int(round(v * scale)) for v in (ufx, ufy, ufw, ufh)]
    mask = np.full((sh, sw), cv2.GC_PR_BGD, np.uint8)
    # Vùng đầu + vai người dùng
    tx1 = max(0, fx - int(fw * 0.55))
    tx2 = min(sw, fx + int(fw * 1.55))
    ty1 = max(0, fy - int(fh * 0.35))
    mask[ty1:sh, tx1:tx2] = cv2.GC_PR_FGD
    # Lõi khuôn mặt là tiền cảnh chắc chắn
    cx1, cx2 = max(0, fx + int(fw * 0.18)), min(sw, fx + int(fw * 0.82))
    cy1, cy2 = max(0, fy + int(fh * 0.18)), min(sh, fy + int(fh * 0.85))
    if cx2 > cx1 and cy2 > cy1:
        mask[cy1:cy2, cx1:cx2] = cv2.GC_FGD

    bg_m = np.zeros((1, 65), np.float64)
    fg_m = np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(small, mask, None, bg_m, fg_m, 2, cv2.GC_INIT_WITH_MASK)
        fg = np.where((mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 255, 0).astype(np.uint8)
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        fg = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, kernel)
        # Chỉ giữ vùng lân cận quanh mặt/vai người dùng để không đè nhầm sang phía idol
        roi = np.zeros_like(fg)
        rx1 = max(0, fx - int(fw * 1.1))
        rx2 = min(sw, fx + int(fw * 1.75))
        ry1 = max(0, fy - int(fh * 0.5))
        roi[ry1:sh, rx1:rx2] = 255
        fg = cv2.bitwise_and(fg, roi)
        ratio = float(np.count_nonzero(fg)) / float(fg.size)
        if not (0.04 <= ratio <= 0.75):
            return None
        fg_full = cv2.resize(fg, (w, h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
        fg_full = cv2.GaussianBlur(fg_full, (0, 0), max(1.2, w / 420.0))
        return (fg_full / 255.0)[..., None]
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
    idol_path = _find_idol_asset(root, meta["file"])
    if idol_path is None:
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

    # Tự động tính tỷ lệ chiều cao theo khuôn mặt người dùng (cỡ đầu tương đương, ngang tầm mắt)
    target_h = max(32, int(round(uh * float(meta.get("heightRatio", 0.85)))))
    px = 0 if side == "left" else max(0, uw - int(round(iw * (target_h / float(max(1, ih))))))
    py = max(0, uh - target_h)

    if user_face is not None and idol_face is not None:
        ufx, ufy, ufw, ufh = user_face
        ifx, ify, ifw, ifh = idol_face
        # Cỡ đầu idol ~92% cỡ đầu người dùng để 2 người đứng ngang hàng tự nhiên
        desired_h = int(round(ih * (ufh * 0.92 / float(max(1, ifh)))))
        min_h = int(round(uh * 0.55))
        max_h = int(round(uh * 0.96))
        target_h = max(min_h, min(max_h, desired_h))
        target_w = max(32, int(round(iw * (target_h / float(max(1, ih))))))
        max_w = max(32, int(round(uw * 0.66)))
        if target_w > max_w:
            ratio = max_w / float(target_w)
            target_w = max_w
            target_h = max(32, int(round(target_h * ratio)))

        scale_i = target_h / float(max(1, ih))
        s_ifx = ifx * scale_i
        s_ify = ify * scale_i
        s_ifw = ifw * scale_i
        s_ifh = ifh * scale_i

        # Canh ngang tầm mặt người dùng (lệch xuống nhẹ 5% cho tự nhiên), nhưng vẫn chạm đáy ảnh
        desired_py = int(round((ufy + ufh * 0.52) - (s_ify + s_ifh * 0.50)))
        py = max(0, min(uh - target_h, desired_py))
        # Nếu idol bị hở đáy ảnh nhiều quá, kéo dài nhẹ target_h tới đáy để không bị lơ lửng
        if py + target_h < uh - int(uh * 0.02):
            extra_scale = (uh - py) / float(max(1, target_h))
            if extra_scale <= 1.22:
                target_h = uh - py
                target_w = max(32, int(round(iw * (target_h / float(max(1, ih))))))
                scale_i = target_h / float(max(1, ih))
                s_ifx = ifx * scale_i
                s_ifw = ifw * scale_i
            else:
                py = uh - target_h

        # Canh ngang: đặt mặt idol sát bên mặt người dùng (cho phép vai ngoài chạm/tràn nhẹ mép ảnh như selfie thật)
        if side == "right":
            min_px = int(round((ufx + ufw * 0.92) - s_ifx))
            px = max(uw - target_w, min(uw - int(s_ifx + s_ifw * 0.72), min_px))
        else:
            max_px = int(round((ufx + ufw * 0.08) - (s_ifx + s_ifw)))
            px = min(0, max(-int(s_ifx * 0.35), max_px))
    else:
        target_w = max(32, int(round(iw * (target_h / float(max(1, ih))))))
        max_w = max(32, int(round(uw * float(meta.get("maxWidthRatio", 0.60)))))
        if target_w > max_w:
            ratio = max_w / float(target_w)
            target_w = max_w
            target_h = max(32, int(round(target_h * ratio)))
        px = 0 if side == "left" else max(0, uw - target_w)
        py = max(0, uh - target_h)

    idol_resized = idol_raw.resize((target_w, target_h), Image.Resampling.LANCZOS)

    # Làm mịn nhẹ biên alpha 1px và đồng bộ ánh sáng bằng OpenCV/NumPy
    idol_np = np.array(idol_resized, dtype=np.uint8)
    idol_np = _harmonize_idol_lighting(user_np, idol_np)
    alpha_f = cv2.GaussianBlur(idol_np[..., 3].astype(np.float32), (3, 3), 0.6)
    idol_np[..., 3] = np.clip(alpha_f, 0, 255).astype(np.uint8)
    idol_final = Image.fromarray(idol_np, mode="RGBA")

    # Tạo bóng đổ mềm phía sau để idol hòa vào ảnh selfie tự nhiên
    shadow_alpha = idol_final.split()[3].point(lambda a: int(a * 0.28))
    shadow_layer = Image.new("RGBA", (uw, uh), (0, 0, 0, 0))
    shadow_img = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 255))
    shadow_img.putalpha(shadow_alpha)
    s_off = max(3, uw // 160)
    shadow_layer.paste(shadow_img, (px - s_off, max(0, py - s_off // 2)))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=max(4.0, uw / 110.0)))

    canvas = user_img.convert("RGBA")
    canvas = Image.alpha_composite(canvas, shadow_layer)
    idol_layer = Image.new("RGBA", (uw, uh), (0, 0, 0, 0))
    idol_layer.paste(idol_final, (px, py), idol_final)
    canvas = Image.alpha_composite(canvas, idol_layer)

    # Đưa phần đầu & vai người dùng lên trước vai trong của idol, nhưng tuyệt đối không che vùng đầu/mặt idol
    if user_face is not None:
        user_bgr = cv2.cvtColor(user_np, cv2.COLOR_RGB2BGR)
        user_fg_alpha = _extract_user_foreground_alpha(user_bgr, user_face)
        if user_fg_alpha is not None:
            ufx, ufy, ufw, ufh = user_face
            # Chỉ giữ phần vai/ngực người dùng phía dưới cằm để đè lên vai idol; không cho mảng nền tối phía trên che mặt idol
            shoulder_y = min(uh, int(round(ufy + ufh * 1.02)))
            if side == "right":
                cut_x = max(0, int(round(ufx + ufw * 1.05)))
                user_fg_alpha[:shoulder_y, cut_x:, :] = 0.0
            else:
                cut_x = min(uw, int(round(ufx - ufw * 0.05)))
                user_fg_alpha[:shoulder_y, :cut_x, :] = 0.0
            if idol_face is not None:
                ifx, ify, ifw, ifh = idol_face
                sc = target_h / float(max(1, ih))
                ix1 = max(0, int(round(px + ifx * sc - ifw * sc * 0.25)))
                iy1 = max(0, int(round(py + ify * sc - ifh * sc * 0.45)))
                ix2 = min(uw, int(round(px + (ifx + ifw) * sc + ifw * sc * 0.25)))
                iy2 = min(uh, int(round(py + (ify + ifh) * sc + ifh * sc * 0.15)))
                if ix2 > ix1 and iy2 > iy1:
                    user_fg_alpha[iy1:iy2, ix1:ix2, :] = 0.0
            comp_rgb = np.array(canvas.convert("RGB"), dtype=np.float32)
            blended_rgb = user_np.astype(np.float32) * user_fg_alpha + comp_rgb * (1.0 - user_fg_alpha)
            canvas = Image.fromarray(np.clip(blended_rgb, 0, 255).astype(np.uint8), mode="RGB").convert("RGBA")

    out_buf = io.BytesIO()
    canvas.convert("RGB").save(out_buf, format="PNG", optimize=True)
    return out_buf.getvalue()
