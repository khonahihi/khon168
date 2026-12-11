"""Danh mục thống nhất cho toàn bộ hệ thống Camera KHON168.

Phân tách rõ 4 phân hệ:
1. ``standard_camera``: Cấu hình Camera thông thường (flash, HDR, hẹn giờ, video, thư viện ảnh)
   và ranh giới rõ ràng giữa phần cứng/UI (chờ frontend) với phần API backend hỗ trợ.
2. ``digicam``: Các chế độ giả lập máy ảnh số & phim (CCD, Digital, Disposable, Film, Retro,
   Polaroid, VHS, Lomo, Cross, Infrared, NightFlash...) xử lý cục bộ bằng OpenCV/Pillow.
3. ``ai_camera``: Các bộ lọc AI tạo/biến đổi ảnh thực sự qua Cloudflare Workers AI hoặc Gemini.
4. ``photobooth``: Danh sách template 1–4 ô nạp trực tiếp từ thư mục ``images/`` của KHON168.
"""
from __future__ import annotations

from pathlib import Path

from core.composition import DEFAULT_TEMPLATE_DIR, infer_slot_count
from core.filters import LOCAL_FILTERS

# Cấu hình khả năng Camera thông thường (phân định rõ Backend vs Frontend)
STANDARD_CAMERA_CAPABILITIES = {
    "mode": "standard_camera",
    "photoNormalization": {
        "supportedOnBackend": True,
        "endpoint": "/v1/camera/process",
        "features": ["exif_strip", "exif_orient", "max_resolution_guard", "temp_ttl_storage"],
    },
    "flash": {
        "supportedOnBackend": False,
        "requiresFrontend": True,
        "modes": ["off", "on", "auto"],
        "note": "Điều khiển đèn flash phần cứng/màn hình phải thực hiện trên iOS/frontend; backend chỉ nhận metadata.",
    },
    "hdr": {
        "supportedOnBackend": False,
        "requiresFrontend": True,
        "note": "Chụp gộp phơi sáng HDR (AVFoundation) thực hiện trên thiết bị; backend chuẩn hóa ảnh kết quả nếu cần.",
    },
    "timer": {
        "supportedOnBackend": False,
        "requiresFrontend": True,
        "presetsSeconds": [0, 3, 5, 10],
        "note": "Đếm ngược hẹn giờ là logic UI trên frontend.",
    },
    "video": {
        "supportedOnBackend": False,
        "requiresFrontend": True,
        "maxDurationSeconds": 60.0,
        "note": "Quay/nén/cắt video và upload trực tiếp lên Locket/Firebase diễn ra trên client; chưa có pipeline xử lý video trên backend.",
    },
    "gallery": {
        "supportedOnBackend": True,
        "requiresFrontend": True,
        "note": "Thư viện ảnh thiết bị (Camera Roll) do iOS quản lý; backend cung cấp lưu trữ ảnh kết quả tạm thời qua /images/{name} với TTL.",
    },
}

# Danh mục DigiCam & Film (xử lý cục bộ bằng OpenCV/NumPy/Pillow)
DIGICAM_PRESETS: list[dict] = [
    {"id": "digicam_ccd", "name": "CCD Compact 2000s", "group": "digicam", "processing": "filter"},
    {"id": "digicam_digital", "name": "Digital Camera Y2K", "group": "digicam", "processing": "filter"},
    {"id": "digicam_disposable", "name": "Máy Ảnh Dùng 1 Lần", "group": "digicam", "processing": "filter"},
    {"id": "digicam_film_warm", "name": "Film Ấm", "group": "film", "processing": "filter"},
    {"id": "digicam_film_green", "name": "Film Xanh Fuji", "group": "film", "processing": "filter"},
    {"id": "digicam_film_vintage", "name": "Film Cổ Điển", "group": "film", "processing": "filter"},
    {"id": "digicam_retro70", "name": "Retro Thập Niên 70", "group": "retro", "processing": "filter"},
    {"id": "digicam_polaroid", "name": "Polaroid Lấy Liền", "group": "polaroid", "processing": "filter"},
    {"id": "digicam_vhs", "name": "Băng VHS 90s", "group": "vhs", "processing": "filter"},
    {"id": "digicam_lomo", "name": "Lomography", "group": "lomo", "processing": "filter"},
    {"id": "digicam_cross", "name": "Cross-Process", "group": "film", "processing": "filter"},
    {"id": "digicam_cinematic", "name": "Cinematic Teal & Orange", "group": "cinematic", "processing": "filter"},
    {"id": "digicam_sepia", "name": "Sepia Nâu Cũ", "group": "retro", "processing": "filter"},
    {"id": "digicam_pastel", "name": "Pastel Dịu", "group": "tone", "processing": "filter"},
    {"id": "digicam_matte", "name": "Matte Phẳng", "group": "tone", "processing": "filter"},
    {"id": "digicam_bright", "name": "Sáng Trong High-Key", "group": "tone", "processing": "filter"},
    {"id": "digicam_moody", "name": "Moody Trầm Tối", "group": "tone", "processing": "filter"},
    {"id": "digicam_infrared", "name": "Hồng Ngoại Infrared", "group": "experimental", "processing": "filter"},
    {"id": "digicam_nightflash", "name": "Night Flash Tiệc Đêm", "group": "digicam", "processing": "filter"},
    {"id": "digicam_noir", "name": "Đen Trắng Noir", "group": "retro", "processing": "filter"},
    # Nhóm photo_effect_* của KHON168
    {"id": "photo_effect_co_dien", "name": "Nâu Cổ Điển", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_dem_xanh", "name": "Đêm Xanh", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_film", "name": "Film 35mm", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_matte", "name": "Xám Matte", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_nhat", "name": "Tông Phai", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_pastel", "name": "Pastel Dịu", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_teal_va_cam", "name": "Xanh Teal & Cam", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_trang_den", "name": "Trắng Đen", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_tuong_phan", "name": "Tương Phản Cao", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_am_ap", "name": "Nắng Ấm", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_mat_lanh", "name": "Xanh Mát Lạnh", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_am_mat_ong", "name": "Vàng Mật Ong", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_blue_hour", "name": "Blue Hour", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_film_nau", "name": "Film Nâu", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_hong_milk", "name": "Hồng Sữa", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_lo_sang_film", "name": "Film Lộ Sáng", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_matcha", "name": "Xanh Matcha", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_tim_y2k", "name": "Tím Y2K", "group": "camera_filters", "processing": "filter"},
    {"id": "photo_effect_xanh_film", "name": "Xanh Film", "group": "camera_filters", "processing": "filter"},
]

# Danh mục Effect Pipeline sáng tạo & lớp hậu kỳ (Blur / Glow / Grain / Light Leak / Artistic)
CREATIVE_EFFECT_PRESETS: list[dict] = [
    {"id": "fx_watercolor", "name": "Tranh Màu Nước", "group": "artistic", "processing": "filter"},
    {"id": "fx_pixel_blocks", "name": "Khối Pixel 3D", "group": "artistic", "processing": "filter"},
    {"id": "fx_cartoon", "name": "Hoạt Hình K-Means", "group": "artistic", "processing": "filter"},
    {"id": "fx_pencil_sketch", "name": "Vẽ Chì Than", "group": "artistic", "processing": "filter"},
    {"id": "fx_neon_glow", "name": "Viền Neon Phát Sáng", "group": "lighting", "processing": "filter"},
    {"id": "fx_disco", "name": "Ánh Sáng Tiệc Disco", "group": "lighting", "processing": "filter"},
    {"id": "fx_underwater", "name": "Khúc Xạ Dưới Nước", "group": "atmosphere", "processing": "filter"},
    {"id": "fx_fireworks", "name": "Pháo Hoa Đêm", "group": "lighting", "processing": "filter"},
    {"id": "fx_snow_fall", "name": "Mùa Đông Tuyết Rơi", "group": "atmosphere", "processing": "filter"},
    {"id": "fx_golden_hour", "name": "Nắng Hoàng Hôn", "group": "lighting", "processing": "filter"},
    {"id": "fx_blue_hour", "name": "Giờ Xanh", "group": "lighting", "processing": "filter"},
    {"id": "fx_cutesy", "name": "Pastel Dễ Thương", "group": "overlay", "processing": "filter"},
    {"id": "fx_sweet_hearts", "name": "Trái Tim Lấp Lánh", "group": "overlay", "processing": "filter"},
    {"id": "fx_love_bug", "name": "Love Bug", "group": "overlay", "processing": "filter"},
    {"id": "fx_soft_blur", "name": "Làm Mềm Dreamy", "group": "layer", "processing": "filter"},
    {"id": "fx_bloom_glow", "name": "Quầng Sáng Bloom", "group": "layer", "processing": "filter"},
    {"id": "fx_film_grain", "name": "Hạt Phim 35mm", "group": "layer", "processing": "filter"},
    {"id": "fx_vignette", "name": "Tối Góc Ống Kính", "group": "layer", "processing": "filter"},
    {"id": "fx_light_leak", "name": "Vệt Sáng Lọt Buồng Phim", "group": "layer", "processing": "filter"},
    {"id": "fx_chromatic", "name": "Lệch Kênh RGB", "group": "layer", "processing": "filter"},
    {"id": "fx_date_stamp", "name": "Dấu Ngày Tháng LED", "group": "layer", "processing": "filter"},
]

# Danh mục AI Camera / AI Filter của KHON168 (chạy qua Cloudflare Workers AI hoặc Gemini)
AI_PRESETS: dict[str, dict] = {
    "ai_rose_flower": {
        "name": "Ngậm Hoa Hồng",
        "group": "appearance",
        "prompt": "Show the person in the photo with the exact same pose and background, but have them with a single rose in their mouth. If no person is present in the input, do not add anything to the output.",
    },
    "ai_shrek_ogre": {
        "name": "Tai Ogre Shrek",
        "group": "costume",
        "prompt": "Show the person in the photo with the exact same pose and background, but transform them into Shrek with rounded ears, and rustic clothing while preserving the pose. Keep their hairstyle, but make it look natural in the Shrek style.",
    },
    "ai_superhero_cape": {
        "name": "Siêu Anh Hùng",
        "group": "costume",
        "prompt": "Show the person in the photo with the exact same pose and background, but suit them up like a superhero in a blue and red outfit with a flowing cape while keeping their pose and framing identical.",
    },
    "ai_spooky_ghost": {
        "name": "Bóng Ma Nhỏ",
        "group": "mischief",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, but subtly insert a realistic-looking ghost somewhere in the background. If no person is present, do not add any people to the output.",
    },
    "ai_pirate_hat": {
        "name": "Mũ Cướp Biển",
        "group": "costume",
        "prompt": "Show the person in the photo with the exact same pose and background, but dress them like a pirate while keeping their pose and facial expression identical.",
    },
    "ai_volcano_lava": {
        "name": "Núi Lửa Dung Nham",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, background, and facial expression, but replace the ground with molten lava, glowing magma cracks, and volcanic sparks while keeping them rooted to the spot. If no face is present, do not show any people in the output.",
    },
    "ai_rain_storm": {
        "name": "Mưa Bão Sấm Sét",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, facial features, and framing, surrounded by dramatic rain storm lighting and thunderclouds while preserving their identity.",
    },
    "ai_fortnite_llama": {
        "name": "Llama Game 3D",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, but render the entire scene in a stylized colorful 3D video game art style. Show no extra overlays or text.",
    },
    "ai_watercolor_art": {
        "name": "Tranh Màu Nước",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, but render the entire scene as a watercolor painting with flowing brush strokes.",
    },
    "ai_golden_hour": {
        "name": "Nắng Hoàng Hôn",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, but make the scene look like it was captured during peak golden hour with warm sunlight and long shadows.",
    },
    "ai_jungle_leaf": {
        "name": "Rừng Nhiệt Đới",
        "group": "appearance",
        "prompt": "Show the person in the photo with the exact same pose, background, and facial expression, but with their background surroundings overgrown with lush tropical plants in a seamless way.",
    },
    "ai_cute_zombie": {
        "name": "Zombie Chibi",
        "group": "mischief",
        "prompt": "Show the person in the photo with the exact same pose and background, but turn them into a cute stylized zombie while keeping their pose and expression identical.",
    },
    "ai_fireworks": {
        "name": "Pháo Hoa Rực Rỡ",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose and background, but fill the night sky with colorful exploding fireworks reflecting light onto the subject.",
    },
    "ai_harry_potter": {
        "name": "Phù Thủy Học Đường",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose and background, dressed in a classic wizard school robe while keeping their pose and framing identical.",
    },
    "ai_minecraft": {
        "name": "Khối Vuông 3D",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, stylized as voxel 3D block characters in a blocky world.",
    },
    "ai_fire_flame": {
        "name": "Ngọn Lửa Rực Cháy",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose and background, with a cinematic staged flame glow in front of the subject lighting their features naturally.",
    },
    "ai_giant_spider": {
        "name": "Nhện Khổng Lồ",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, with a realistic spider perched on their shoulder.",
    },
    "ai_ocean_underwater": {
        "name": "Thủy Cung Đại Dương",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose, background, and facial expression, as if submerged in a sunlit clear ocean underwater scene.",
    },
    "ai_ufo_alien": {
        "name": "UFO & Alien",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose and background, with a subtle UFO hovering in the distant sky.",
    },
    "ai_sweet_hearts": {
        "name": "Sweet Hearts",
        "group": "holiday",
        "prompt": "Show the person in the photo with the exact same pose and background, surrounded by soft glowing floating heart bokeh lights.",
    },
}


def get_ai_prompt(effect_id: str) -> str | None:
    """Lấy prompt chuẩn của preset AI theo effect_id."""
    item = AI_PRESETS.get(effect_id)
    return item["prompt"] if item else None


def list_photobooth_presets(template_dir: Path | None = None) -> list[dict]:
    """Quét thư mục images/ để trả về danh sách template Photobooth & Frame hiện có."""
    root = template_dir or DEFAULT_TEMPLATE_DIR
    if not root.is_dir():
        return []
    items: list[dict] = []
    for p in sorted(root.glob("*.png")):
        pid = p.stem
        if pid.startswith(("pb_khung", "cmt_", "trend_")) or pid == "weekday_depth":
            items.append(
                {
                    "id": pid,
                    "file": p.name,
                    "slotCount": infer_slot_count(pid),
                    "processing": "photobooth",
                }
            )
    return items


def build_unified_catalog(template_dir: Path | None = None, *, ai_providers: list[str] | None = None) -> dict:
    """Tổng hợp toàn bộ danh mục 4 phân hệ Camera của KHON168."""
    pb_items = list_photobooth_presets(template_dir)
    ai_items = [
        {
            "id": aid,
            "name": meta["name"],
            "group": meta["group"],
            "processing": "ai",
            "hasIcon": ((template_dir or DEFAULT_TEMPLATE_DIR) / f"{aid}.png").is_file(),
        }
        for aid, meta in AI_PRESETS.items()
    ]
    digicam_items = [item for item in DIGICAM_PRESETS if item["id"] in LOCAL_FILTERS]
    creative_items = [item for item in CREATIVE_EFFECT_PRESETS if item["id"] in LOCAL_FILTERS]

    return {
        "project": "KHON168",
        "modes": ["standard_camera", "digicam", "ai_camera", "photobooth"],
        "standardCamera": STANDARD_CAMERA_CAPABILITIES,
        "digicam": {
            "count": len(digicam_items),
            "items": digicam_items,
        },
        "effects": {
            "count": len(creative_items),
            "supportsPipeline": True,
            "maxPipelineSteps": 6,
            "items": creative_items,
        },
        "aiCamera": {
            "enabled": bool(ai_providers),
            "providers": ai_providers or [],
            "count": len(ai_items),
            "items": ai_items,
        },
        "photobooth": {
            "count": len(pb_items),
            "items": pb_items,
        },
    }
