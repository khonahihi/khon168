"""Bảng ánh xạ bộ lọc cục bộ và giao diện gọi Effect Pipeline cho KHON168.

Tận dụng trực tiếp ``core.effects`` để tránh trùng lặp thuật toán, hỗ trợ
cả lọc đơn lẻ (``apply_local_filter``) lẫn kết hợp nhiều lớp với cường độ
tùy chỉnh (``apply_pipeline``).
"""
from __future__ import annotations

from core.effects import EffectError, apply_effect_pipeline

# Ánh xạ thống nhất effectId -> handler trong core.effects.EFFECT_HANDLERS
LOCAL_FILTERS = {
    # 1. Nhóm DigiCam & Film chuẩn hóa của KHON168
    "digicam_ccd": "cam_ccd",
    "digicam_digital": "cam_digicam",
    "digicam_disposable": "cam_disposable",
    "digicam_film_warm": "cam_film_warm",
    "digicam_film_green": "cam_film_green",
    "digicam_film_vintage": "fx_film_vintage",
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
    "digicam_noir": "fx_bw_noir",
    # 2. Nhóm Camera Filters gốc của KHON168 (forceGold.js)
    "photo_effect_co_dien": "cam_retro70",
    "photo_effect_dem_xanh": "cam_nightflash",
    "photo_effect_film": "cam_film_warm",
    "photo_effect_matte": "cam_matte",
    "photo_effect_nhat": "cam_pastel",
    "photo_effect_pastel": "cam_pastel",
    "photo_effect_teal_va_cam": "cam_cinematic",
    "photo_effect_trang_den": "fx_bw_noir",
    "photo_effect_tuong_phan": "cam_ccd",
    "photo_effect_am_ap": "fx_golden_hour",
    "photo_effect_mat_lanh": "cam_moody",
    "photo_effect_am_mat_ong": "cam_film_warm",
    "photo_effect_blue_hour": "fx_blue_hour",
    "photo_effect_film_nau": "cam_sepia",
    "photo_effect_hong_milk": "cam_bright",
    "photo_effect_lo_sang_film": "cam_disposable",
    "photo_effect_matcha": "cam_film_green",
    "photo_effect_tim_y2k": "cam_digicam",
    "photo_effect_xanh_film": "cam_film_green",
    # 3. Hiệu ứng sáng tạo, ánh sáng, nghệ thuật & hạt (kế thừa chọn lọc)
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
    # 4. Lớp hiệu ứng thành phần (Blur / Glow / Grain / Vignette / Light Leak / Chromatic / Date Stamp)
    "fx_soft_blur": "fx_soft_blur",
    "fx_bloom_glow": "fx_bloom_glow",
    "fx_film_grain": "fx_film_grain",
    "fx_vignette": "fx_vignette",
    "fx_light_leak": "fx_light_leak",
    "fx_chromatic": "fx_chromatic",
    "fx_date_stamp": "fx_date_stamp",
    # 5. Alias tương thích tên rút gọn / Locket native IDs
    "ccd": "cam_ccd",
    "digicam": "cam_digicam",
    "disposable": "cam_disposable",
    "retro70": "cam_retro70",
    "polaroid": "cam_polaroid",
    "vhs": "cam_vhs",
    "lomo": "cam_lomo",
    "cross": "cam_cross",
    "infrared": "cam_infrared",
    "nightflash": "cam_nightflash",
    "noir": "fx_bw_noir",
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
