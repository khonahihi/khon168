"""Bảng ánh xạ bộ lọc cục bộ và giao diện gọi Effect Pipeline cho KHON168.

Tận dụng trực tiếp ``core.effects`` để tránh trùng lặp thuật toán, hỗ trợ
cả lọc đơn lẻ (``apply_local_filter``) lẫn kết hợp nhiều lớp với cường độ
tùy chỉnh (``apply_pipeline``).
"""
from __future__ import annotations

from core.effects import EffectError, apply_effect_pipeline

# Ánh xạ thống nhất effectId -> handler trong core.effects.EFFECT_HANDLERS
LOCAL_FILTERS = {
    # 1. Hiệu ứng sáng tạo, ánh sáng, nghệ thuật & hạt (kế thừa chọn lọc)
    "fx_watercolor": "fx_watercolor",
    "fx_pixel_blocks": "fx_pixel_blocks",
    "fx_cartoon": "fx_cartoon",
    "fx_disco": "fx_disco",
    "fx_underwater": "fx_underwater",
    "fx_fireworks": "fx_fireworks",
    "fx_cutesy": "fx_cutesy",
    "fx_sweet_hearts": "fx_sweet_hearts",
    "fx_love_bug": "fx_love_bug",
    "fx_snow_fall": "fx_snow_fall",
    "fx_pencil_sketch": "fx_pencil_sketch",
    "fx_neon_glow": "fx_neon_glow",
    "fx_golden_hour": "fx_golden_hour",
    "fx_blue_hour": "fx_blue_hour",
    "fx_film_vintage": "fx_film_vintage",
    "fx_bw_noir": "fx_bw_noir",
    # 2. Lớp hiệu ứng thành phần (Blur / Glow / Grain / Vignette / Light Leak / Chromatic / Date Stamp)
    "fx_soft_blur": "fx_soft_blur",
    "fx_bloom_glow": "fx_bloom_glow",
    "fx_film_grain": "fx_film_grain",
    "fx_vignette": "fx_vignette",
    "fx_light_leak": "fx_light_leak",
    "fx_chromatic": "fx_chromatic",
    "fx_date_stamp": "fx_date_stamp",
    "weekday_depth": "fx_weekday_depth",
    # 3. Alias tương thích Locket native IDs
    "cutesy": "fx_cutesy",
    "love_bug": "fx_love_bug",
    "disco_lights": "fx_disco",
    "sweet_hearts": "fx_sweet_hearts",
}


class FilterError(Exception):
    """Lỗi khi áp dụng bộ lọc màu hoặc Effect Pipeline."""


def apply_local_filter(data: bytes, effect_id: str, intensity: float = 1.0) -> bytes:
    """Áp dụng một bộ lọc cục bộ lên ảnh với cường độ ``intensity`` (0.0..1.0)."""
    try:
        return apply_effect_pipeline(data, [{"id": effect_id, "intensity": intensity}], LOCAL_FILTERS)
    except EffectError as exc:
        raise FilterError(str(exc)) from exc


def apply_pipeline(data: bytes, effects: list[dict | str]) -> bytes:
    """Chạy chuỗi nhiều hiệu ứng và điều chỉnh cường độ từng bước."""
    try:
        return apply_effect_pipeline(data, effects, LOCAL_FILTERS)
    except EffectError as exc:
        raise FilterError(str(exc)) from exc
