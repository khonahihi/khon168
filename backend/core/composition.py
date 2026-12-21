"""Ghép ảnh Photobooth và khung viền cục bộ (offline) bằng Pillow & OpenCV.

Chỉ module gọi (app.py) mới tải ảnh nguồn; module này tuyệt đối không mở URL,
không gọi API bên ngoài và không ghi ảnh gốc của người dùng xuống ổ đĩa.

Hỗ trợ hai chế độ nạp template:
1. Theo file manifest ``render-presets.json`` (nếu tồn tại).
2. Tự động nhận diện trực tiếp từ thư mục ``images/`` của KHON168
   (``pb_khung1_*``, ``pb_khung2_*``, ``pb_khung3_*``, ``pb_khung4_*``, ``cmt_*``)
   bằng cách phân tích kênh alpha để tìm các ô trong suốt hoặc chia lưới chuẩn.
"""
from __future__ import annotations

import io
import json
import os
import re
import threading
import warnings
from dataclasses import dataclass
from pathlib import Path

from .facecrop import centering, find_faces

try:
    from PIL import Image, ImageOps
except ImportError:  # Vẫn giữ /health hoạt động nếu thiếu Pillow khi kiểm tra môi trường
    Image = ImageOps = None

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 25_000_000

BACKEND_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = BACKEND_ROOT.parent
DEFAULT_TEMPLATE_DIR = Path(os.getenv("TEMPLATE_DIR", str(REPO_ROOT / "images"))).resolve()
DEFAULT_MANIFEST_PATH = Path(
    os.getenv("PRESET_MANIFEST_PATH", str(BACKEND_ROOT / "assets" / "render-presets.json"))
).resolve()

PRESET_ID_RE = re.compile(r"[a-zA-Z0-9_\- ]{1,100}")
ASSET_PATH_RE = re.compile(r"assets/filters/[a-f0-9]{64}\.png\Z")
MIME_FORMAT = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}

_PRESET_CACHE_LOCK = threading.Lock()
_PRESET_CACHE: dict[str, "Preset"] = {}


class CompositionError(Exception):
    """Lỗi nghiệp vụ hoặc cấu hình khi ghép ảnh Photobooth."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _fail(status: int, code: str, message: str):
    raise CompositionError(status, code, message)


@dataclass(frozen=True)
class Preset:
    """Thông tin khung mẫu đã xác thực kèm kích thước và danh sách tọa độ các ô ảnh."""

    asset: Path
    size: tuple[int, int]
    slots: tuple[tuple[int, int, int, int], ...]
    overlapping_bounds: bool
    full_canvas_overlay: bool = False


def infer_slot_count(preset_id: str) -> int:
    """Suy ra số lượng ô ảnh mặc định dựa trên tiền tố ID của KHON168."""
    lower = preset_id.lower()
    if lower.startswith("pb_khung2_") or "_2x1_" in lower or "_2s" in lower:
        return 2
    if lower.startswith("pb_khung3_") or "_3x1_" in lower or "_3r" in lower:
        return 3
    if lower.startswith("pb_khung4_") or "_4cut" in lower or "_2x2" in lower:
        return 4
    return 1


def _dimensions(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 2
        and all(type(part) is int and part > 0 for part in value)
        and value[0] * value[1] <= MAX_PIXELS
    )


def _has_overlapping_bounds(slots: list[tuple[int, int, int, int]]) -> bool:
    for idx, (x, y, w, h) in enumerate(slots):
        for bx, by, bw, bh in slots[:idx]:
            if x < bx + bw and bx < x + w and y < by + bh and by < y + h:
                return True
    return False


def _fallback_grid_slots(width: int, height: int, count: int) -> list[tuple[int, int, int, int]]:
    """Tạo lưới tọa độ mặc định khi ảnh overlay trong suốt toàn khung (không có ô khoét riêng)."""
    if count == 1:
        return [(0, 0, width, height)]
    if count == 2:
        gap = max(8, int(height * 0.02))
        slot_h = (height - gap) // 2
        return [(0, 0, width, slot_h), (0, slot_h + gap, width, height - slot_h - gap)]
    if count == 3:
        gap = max(8, int(height * 0.015))
        slot_h = (height - 2 * gap) // 3
        return [
            (0, 0, width, slot_h),
            (0, slot_h + gap, width, slot_h),
            (0, 2 * (slot_h + gap), width, height - 2 * (slot_h + gap)),
        ]
    # 4 ô dạng lưới 2x2
    gap_x = max(8, int(width * 0.02))
    gap_y = max(8, int(height * 0.02))
    slot_w = (width - gap_x) // 2
    slot_h = (height - gap_y) // 2
    return [
        (0, 0, slot_w, slot_h),
        (slot_w + gap_x, 0, width - slot_w - gap_x, slot_h),
        (0, slot_h + gap_y, slot_w, height - slot_h - gap_y),
        (slot_w + gap_x, slot_h + gap_y, width - slot_w - gap_x, height - slot_h - gap_y),
    ]


def _detect_slots_from_overlay(overlay_path: Path, expected_count: int) -> tuple[tuple[int, int], list[tuple[int, int, int, int]], bool]:
    """Phân tích kênh alpha của file PNG để tự động xác định kích thước và các ô ghép ảnh."""
    import cv2
    import numpy as np

    raw = overlay_path.read_bytes()
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("Template vượt quá dung lượng cho phép.")

    with Image.open(io.BytesIO(raw)) as im:
        im.load()
        w, h = im.size
        if w < 1 or h < 1 or w * h > MAX_PIXELS:
            raise ValueError("Kích thước template không hợp lệ.")
        rgba = im.convert("RGBA")
        alpha = np.asarray(rgba.getchannel("A"))
        rgba.close()

    # Tìm các vùng liên thông có độ trong suốt (alpha < 245)
    mask = (alpha < 245).astype("uint8")
    num_labels, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=4)
    min_area = max(100, int(w * h * 0.015))

    candidates: list[tuple[int, int, int, int]] = []
    for idx in range(1, num_labels):
        x, y, bw, bh, area = (int(v) for v in stats[idx])
        if area >= min_area and bw > 16 and bh > 16:
            candidates.append((x, y, bw, bh))

    # Nếu chỉ có 1 vùng bao phủ gần như toàn bộ khung -> overlay phủ toàn ảnh (dạng viền/sticker)
    full_canvas = (
        len(candidates) == 1
        and candidates[0][2] >= int(w * 0.92)
        and candidates[0][3] >= int(h * 0.92)
    )
    if full_canvas or len(candidates) != expected_count:
        slots = _fallback_grid_slots(w, h, expected_count)
        return (w, h), slots, True

    # Sắp xếp các ô từ trên xuống dưới, trái sang phải
    candidates.sort(key=lambda s: (s[1] // max(1, h // 10), s[0]))
    return (w, h), candidates, False


def _load_from_manifest(preset_id: str, manifest_file: Path, asset_root: Path) -> Preset | None:
    """Nạp preset từ file render-presets.json nếu có."""
    if not manifest_file.is_file():
        return None
    if manifest_file.stat().st_size > 512 * 1024:
        return None
    manifest = json.loads(manifest_file.read_bytes())
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        return None
    presets = manifest.get("presets", {})
    aliases = manifest.get("aliases", {})
    canonical = aliases.get(preset_id, preset_id)
    entry = presets.get(canonical)
    if not isinstance(entry, dict) or entry.get("kind") not in ("frame", "photobooth"):
        return None

    size, slots, asset = entry.get("size"), entry.get("slots"), entry.get("asset")
    if not _dimensions(size) or not isinstance(slots, list) or len(slots) not in (1, 2, 3, 4):
        raise ValueError()
    if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset):
        raise ValueError()

    checked_slots: list[tuple[int, int, int, int]] = []
    for slot in slots:
        if not isinstance(slot, list) or len(slot) != 4 or any(type(p) is not int for p in slot):
            raise ValueError()
        x, y, w, h = slot
        if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > size[0] or y + h > size[1]:
            raise ValueError()
        checked_slots.append((x, y, w, h))

    root = asset_root.resolve()
    asset_path = (root / Path(asset).name).resolve()
    if not asset_path.is_relative_to(root) or not asset_path.is_file():
        raise ValueError()
    return Preset(
        asset=asset_path,
        size=(size[0], size[1]),
        slots=tuple(checked_slots),
        overlapping_bounds=_has_overlapping_bounds(checked_slots),
        full_canvas_overlay=False,
    )


def _load_preset(preset_id: str, *, manifest_path=None, template_dir=None) -> Preset:
    """Tìm và xác thực thông tin khung ghép theo preset_id."""
    if not isinstance(preset_id, str) or not PRESET_ID_RE.fullmatch(preset_id):
        _fail(400, "unknown_preset", "presetId không hợp lệ.")

    cache_key = f"{preset_id}|{manifest_path or ''}|{template_dir or ''}"
    with _PRESET_CACHE_LOCK:
        cached = _PRESET_CACHE.get(cache_key)
    if cached is not None and cached.asset.is_file():
        return cached

    manifest_file = Path(manifest_path) if manifest_path else DEFAULT_MANIFEST_PATH
    tpl_root = Path(template_dir).resolve() if template_dir else DEFAULT_TEMPLATE_DIR

    try:
        preset = _load_from_manifest(preset_id, manifest_file, manifest_file.parent)
        if preset is None:
            # Tìm trực tiếp trong images/ hoặc trong các thư mục con group_* của KHON168
            candidate = (tpl_root / f"{preset_id}.png").resolve()
            if not candidate.is_relative_to(tpl_root) or not candidate.is_file():
                found = next((p.resolve() for p in tpl_root.rglob(f"{preset_id}.png") if p.is_file()), None)
                if found is None or not found.is_relative_to(tpl_root):
                    _fail(400, "unknown_preset", f"Không tìm thấy template cho presetId '{preset_id}'.")
                candidate = found
            expected_count = infer_slot_count(preset_id)
            size, slots, full_canvas = _detect_slots_from_overlay(candidate, expected_count)
            preset = Preset(
                asset=candidate,
                size=size,
                slots=tuple(slots),
                overlapping_bounds=_has_overlapping_bounds(slots),
                full_canvas_overlay=full_canvas,
            )
    except CompositionError:
        raise
    except (ValueError, TypeError, KeyError, OSError, OverflowError):
        _fail(503, "composition_unavailable", "Khung ghép cục bộ tạm thời không khả dụng.")

    with _PRESET_CACHE_LOCK:
        if len(_PRESET_CACHE) > 512:
            _PRESET_CACHE.clear()
        _PRESET_CACHE[cache_key] = preset
    return preset


def validate_composition_request(preset_id: str, source_count: int, *, manifest_path=None, template_dir=None) -> Preset:
    """Kiểm tra preset và số lượng ảnh đầu vào trước khi tải ảnh từ mạng."""
    preset = _load_preset(preset_id, manifest_path=manifest_path, template_dir=template_dir)
    if type(source_count) is not int or source_count != len(preset.slots):
        _fail(
            400,
            "invalid_source_count",
            f"Preset '{preset_id}' yêu cầu đúng {len(preset.slots)} ảnh, nhận được {source_count}.",
        )
    return preset


def _decode(data: bytes, mime: str, *, overlay: bool = False):
    """Giải mã byte ảnh an toàn, kiểm tra decompression bomb và chuẩn hóa hướng EXIF."""
    if not isinstance(data, bytes) or not data or len(data) > MAX_IMAGE_BYTES or mime not in MIME_FORMAT:
        raise ValueError()
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data), formats=(MIME_FORMAT[mime],)) as check:
            if (
                check.format != MIME_FORMAT[mime]
                or check.width * check.height > MAX_PIXELS
                or check.width < 1
                or check.height < 1
                or getattr(check, "n_frames", 1) != 1
            ):
                raise ValueError()
            if overlay and "A" not in check.getbands() and "transparency" not in check.info:
                raise ValueError()
            check.verify()
        with Image.open(io.BytesIO(data), formats=(MIME_FORMAT[mime],)) as source:
            source.load()
            oriented = ImageOps.exif_transpose(source)
            try:
                return oriented.convert("RGBA")
            finally:
                if oriented is not source:
                    oriented.close()


def _window_masks(alpha, slots):
    """Tạo mặt nạ cắt theo từng ô cửa sổ trong suốt khi các bounding box chồng lấn nhau."""
    import cv2
    import numpy as np

    _, labels, stats, _ = cv2.connectedComponentsWithStats(
        (np.asarray(alpha) < 245).astype("uint8"), connectivity=4
    )
    windows = {tuple(int(v) for v in row[:4]): index for index, row in enumerate(stats) if index}
    if len(set(slots)) != len(slots) or any(slot not in windows for slot in slots):
        return []
    masks = []
    for slot in slots:
        x, y, width, height = slot
        region = labels[y:y + height, x:x + width]
        masks.append(Image.fromarray((region == windows[slot]).astype("uint8") * 255))
    return masks


class _BoundedOutput(io.BytesIO):
    """Bộ đệm xuất ảnh giới hạn tối đa MAX_IMAGE_BYTES."""

    def write(self, value):
        if self.tell() + len(value) > MAX_IMAGE_BYTES:
            raise ValueError("Ảnh kết quả vượt quá giới hạn dung lượng.")
        return super().write(value)


def compose_images(images: list[tuple[bytes, str]], preset_id: str, *, manifest_path=None, template_dir=None):
    """Ghép danh sách ảnh (bytes, mime) vào các ô của khung preset và phủ overlay lên trên."""
    if Image is None:
        _fail(503, "composition_unavailable", "Thư viện xử lý ảnh Pillow chưa sẵn sàng.")
    if not isinstance(images, list) or not 1 <= len(images) <= 4:
        _fail(400, "invalid_source_count", "Cần truyền từ 1 đến 4 ảnh đầu vào.")

    preset = validate_composition_request(
        preset_id, len(images), manifest_path=manifest_path, template_dir=template_dir
    )

    overlay = None
    masks = []
    try:
        overlay = _decode(preset.asset.read_bytes(), "image/png", overlay=True)
        if overlay.size != preset.size:
            raise ValueError()
        if not preset.full_canvas_overlay and preset.overlapping_bounds:
            alpha = overlay.getchannel("A")
            try:
                masks = _window_masks(alpha, preset.slots)
            finally:
                alpha.close()
    except Exception:
        if overlay is not None:
            overlay.close()
        _fail(503, "composition_unavailable", "Không thể giải mã khung overlay cục bộ.")

    canvas = Image.new("RGBA", preset.size, (255, 255, 255, 255))
    try:
        for source_index, image in enumerate(images):
            try:
                if not isinstance(image, tuple) or len(image) != 2:
                    raise ValueError()
                source = _decode(*image)
            except Exception:
                _fail(415, "invalid_image", "Ảnh đầu vào phải là PNG, JPEG hoặc WebP hợp lệ.")

            try:
                x, y, width, height = preset.slots[source_index]
                faces = find_faces(source)
                fitted = ImageOps.fit(
                    source,
                    (width, height),
                    method=Image.Resampling.LANCZOS,
                    centering=centering(source.size, (width, height), faces),
                )
                try:
                    if masks:
                        fitted.putalpha(
                            Image.composite(
                                fitted.getchannel("A"),
                                Image.new("L", fitted.size),
                                masks[source_index],
                            )
                        )
                    canvas.alpha_composite(fitted, (x, y))
                finally:
                    fitted.close()
            finally:
                source.close()

        canvas.alpha_composite(overlay)
        try:
            with _BoundedOutput() as output:
                # Tạo canvas mới giúp loại bỏ toàn bộ EXIF, ICC, GPS khỏi ảnh xuất ra
                canvas.save(output, format="PNG")
                generated = output.getvalue()
        except Exception:
            _fail(502, "composition_too_large", "Ảnh sau khi ghép vượt quá giới hạn dung lượng.")
    finally:
        overlay.close()
        for mask in masks:
            mask.close()
        canvas.close()

    return generated, "image/png", {"sourceImageCount": len(images), "slotCount": len(preset.slots)}
