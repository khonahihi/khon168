"""Danh mục thống nhất cho toàn bộ hệ thống Camera KHON168.

Phân tách rõ 3 phân hệ:
1. ``standard_camera``: Cấu hình Camera thông thường (flash, HDR, hẹn giờ, video, thư viện ảnh)
   và ranh giới rõ ràng giữa phần cứng/UI (chờ frontend) với phần API backend hỗ trợ.
2. ``ai_camera``: Các bộ lọc AI tạo/biến đổi ảnh thực sự qua Cloudflare Workers AI hoặc Gemini.
3. ``photobooth``: Danh sách template 1–4 ô nạp trực tiếp từ thư mục ``images/`` của KHON168.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.composition import DEFAULT_TEMPLATE_DIR, infer_slot_count
from core.filters import LOCAL_FILTERS
from core.fortune import FORTUNE_PRESETS
from core.idol_selfie import list_idol_selfie_presets

DEFAULT_REF_DIR = Path(__file__).resolve().parents[1] / "refs"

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
    "ai_giai_bai": {
        "name": "Giải Bài Tập AI",
        "group": "studio_ai",
        "prompt": "Solve the exercise visible in the photo.",
    },
    "ai_gojo_satoru": {
        "name": "Gojo Satoru",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose and background, wearing Gojo Satoru's dark jujutsu uniform, blindfold or glowing blue eyes, and subtle cursed energy aura.",
    },
    "ai_jollibee": {
        "name": "Jollibee",
        "group": "mischief",
        "prompt": "Show the person in the photo with the exact same pose and background, wearing a cute red Jollibee bee mascot hat and holding a bucket of crispy fried chicken.",
    },
    "ai_mu_ngu_khoc": {
        "name": "MU Ngủ Khóc",
        "group": "mischief",
        "prompt": "Show the person in the photo with the exact same pose and background, wearing a red football jersey with humorous sleepy crying cartoon tears.",
    },
    "ai_nak_ve_than": {
        "name": "Nakroth Vệ Thần",
        "group": "ai_3d",
        "prompt": "Show the person in the photo with the exact same pose and background, wearing futuristic glowing blue cyber-knight armor with twin energy blades behind them.",
    },
    "ai_shopee_food": {
        "name": "Shipper ShopeeFood",
        "group": "mischief",
        "prompt": "Show the person in the photo with the exact same pose and background, wearing an orange food delivery helmet and jacket with a delivery box.",
    },
    "ai_tai_tho": {
        "name": "Tai Thỏ Dễ Thương",
        "group": "appearance",
        "prompt": "Show the person in the photo with the exact same pose, expression, and background, wearing cute fluffy pastel bunny ears headband.",
    },
    "ai_cr7_portugal": {
        "name": "CR7 Bồ Đào Nha",
        "group": "khon_boi",
        "reference_image": "ai_cr7_portugal.png",
        "prompt": (
            "Virtual try-on edit: Keep the exact camera framing, crop, head size, body scale, pose, face, facial expression, "
            "hairstyle, skin tone, natural arms, lighting, and exact original background from the first image. "
            "Do NOT zoom out, do NOT shrink the person, and do NOT generate legs, shorts, or shoes that are not in the first image. "
            "Replace ONLY the visible upper-body shirt with a crimson-red short-sleeve Portugal World Cup football jersey from the reference image: "
            "subtle horizontal wavy pattern, teal-green V-neck collar and sleeve cuff trim, small white sportswear logo on the right chest, "
            "national crest on the left chest, white number 7 centered on the chest, and a blue captain armband on the left sleeve. "
            "Match natural fabric folds and shadows to the first image."
        ),
    },
    "ai_messi_argentina": {
        "name": "Messi Argentina",
        "group": "khon_boi",
        "reference_image": "ai_messi_argentina.png",
        "prompt": (
            "Virtual try-on edit: Keep the exact camera framing, crop, head size, body scale, pose, face, facial expression, "
            "hairstyle, skin tone, natural arms without adding tattoos, lighting, and exact original background from the first image. "
            "Do NOT zoom out, do NOT shrink the person, and do NOT generate legs, shorts, or shoes that are not in the first image. "
            "Replace ONLY the visible upper-body shirt with a white and sky-blue vertical striped Argentina World Cup football jersey from the reference image: "
            "dark navy collar, sleeve trim, and shoulder stripes, gold sportswear logo on the right chest, gold champions shield centered above a dark navy number 10, "
            "and gold crest with 3 stars on the left chest. Match natural fabric folds and lighting to the first image."
        ),
    },
    "ai_neymar_brazil": {
        "name": "Neymar Brazil",
        "group": "khon_boi",
        "reference_image": "ai_neymar_brazil.png",
        "prompt": (
            "Virtual try-on edit: Keep the exact camera framing, crop, head size, body scale, pose, face, facial expression, "
            "hairstyle, skin tone, natural arms without adding tattoos, lighting, and exact original background from the first image. "
            "Do NOT zoom out, do NOT shrink the person, and do NOT generate legs, shorts, or shoes that are not in the first image. "
            "Replace ONLY the visible upper-body shirt with a bright canary-yellow Brazil World Cup football jersey from the reference image: "
            "teal-blue collar and sleeve trim, teal sportswear swoosh on the right chest, national crest with 5 stars on the left chest, "
            "and royal-blue number 10 centered on the chest. Match natural fabric folds and lighting to the first image."
        ),
    },
    "ai_barcelona": {
        "name": "Barcelona",
        "group": "khon_boi",
        "reference_image": "ai_barcelona.png",
        "prompt": (
            "Virtual try-on edit: Keep the exact camera framing, crop, head size, body scale, pose, face, facial expression, "
            "hairstyle, skin tone, natural arms, lighting, and exact original background from the first image. "
            "Do NOT zoom out, do NOT shrink the person, and do NOT generate legs, shorts, or shoes that are not in the first image. "
            "Replace ONLY the visible upper-body shirt with the current season FC Barcelona home football jersey from the reference image: "
            "deep blaugrana blue and garnet red design, club crest on the left chest, sportswear logo on the right chest, and sponsor print across the front. "
            "Match natural fabric folds and lighting to the first image."
        ),
    },
    "ai_real_madrid": {
        "name": "Real Madrid",
        "group": "khon_boi",
        "reference_image": "ai_real_madrid.png",
        "prompt": (
            "Virtual try-on edit: Keep the exact camera framing, crop, head size, body scale, pose, face, facial expression, "
            "hairstyle, skin tone, natural arms, lighting, and exact original background from the first image. "
            "Do NOT zoom out, do NOT shrink the person, and do NOT generate legs, shorts, or shoes that are not in the first image. "
            "Replace ONLY the visible upper-body shirt with the current season Real Madrid home football jersey from the reference image: "
            "clean crisp white jersey with dark/gold trim and shoulder stripes, club crest on the left chest, sportswear logo on the right chest, and front sponsor print. "
            "Match natural fabric folds and lighting to the first image."
        ),
    },
    "ai_man_united": {
        "name": "Man United",
        "group": "khon_boi",
        "reference_image": "ai_man_united.png",
        "prompt": (
            "Virtual try-on edit: Keep the exact camera framing, crop, head size, body scale, pose, face, facial expression, "
            "hairstyle, skin tone, natural arms, lighting, and exact original background from the first image. "
            "Do NOT zoom out, do NOT shrink the person, and do NOT generate legs, shorts, or shoes that are not in the first image. "
            "Replace ONLY the visible upper-body shirt with the current season Manchester United home football jersey from the reference image: "
            "classic vibrant red jersey with black/white collar and shoulder stripes, club crest on the left chest, sportswear logo on the right chest, and front sponsor print. "
            "Match natural fabric folds and lighting to the first image."
        ),
    },
}

_VN_TZ = timezone(timedelta(hours=7))
_WEEKDAY_NAMES_VI = (
    "THỨ HAI",
    "THỨ BA",
    "THỨ TƯ",
    "THỨ NĂM",
    "THỨ SÁU",
    "THỨ BẢY",
    "CHỦ NHẬT",
)


def _current_vietnam_weekday() -> str:
    """Trả về tên thứ tiếng Việt in hoa theo múi giờ Việt Nam (UTC+7)."""
    return _WEEKDAY_NAMES_VI[datetime.now(_VN_TZ).weekday()]


def get_ai_prompt(effect_id: str) -> str | None:
    """Lấy prompt chuẩn của preset AI theo effect_id."""
    item = AI_PRESETS.get(effect_id)
    if not item:
        return None
    prompt = item["prompt"]
    if "{WEEKDAY_VI}" in prompt:
        prompt = prompt.replace("{WEEKDAY_VI}", _current_vietnam_weekday())
    return prompt


def get_ai_reference_image(effect_id: str, ref_dir: Path | None = None) -> tuple[bytes, str] | None:
    """Nạp ảnh tham chiếu (bytes, mime) nếu preset AI có khai báo ``reference_image``."""
    item = AI_PRESETS.get(effect_id)
    if not item:
        return None
    ref_name = item.get("reference_image")
    if not ref_name:
        return None
    base_dir = ref_dir or DEFAULT_REF_DIR
    ref_path = (base_dir / Path(ref_name).name).resolve()
    if not ref_path.is_file():
        return None
    ext = ref_path.suffix.lower()
    mime = "image/webp" if ext == ".webp" else "image/jpeg" if ext in (".jpg", ".jpeg") else "image/png"
    return ref_path.read_bytes(), mime


def list_photobooth_presets(template_dir: Path | None = None) -> list[dict]:
    """Quét thư mục images/ để trả về danh sách template Photobooth & Frame hiện có."""
    root = template_dir or DEFAULT_TEMPLATE_DIR
    if not root.is_dir():
        return []
    items: list[dict] = []
    seen: set[str] = set()
    for p in sorted(root.rglob("*.png")):
        pid = p.stem
        if pid.startswith(("pb_khung", "cmt_", "trend_")) and pid not in seen:
            seen.add(pid)
            rel = p.relative_to(root).as_posix()
            items.append(
                {
                    "id": pid,
                    "file": rel,
                    "slotCount": infer_slot_count(pid),
                    "processing": "photobooth",
                }
            )
    return items


def build_unified_catalog(template_dir: Path | None = None, *, ai_providers: list[str] | None = None) -> dict:
    """Tổng hợp toàn bộ danh mục 3 phân hệ Camera của KHON168."""
    pb_items = list_photobooth_presets(template_dir)
    ai_items = [
        {
            "id": aid,
            "name": meta["name"],
            "group": meta["group"],
            "processing": "ai",
            "hasIcon": ((template_dir or DEFAULT_TEMPLATE_DIR) / f"{aid}.png").is_file()
            or any((template_dir or DEFAULT_TEMPLATE_DIR).rglob(f"{aid}.png")),
        }
        for aid, meta in AI_PRESETS.items()
    ]
    creative_items = [item for item in CREATIVE_EFFECT_PRESETS if item["id"] in LOCAL_FILTERS]
    idol_items = list_idol_selfie_presets(template_dir)

    return {
        "project": "KHON168",
        "modes": ["standard_camera", "ai_camera", "photobooth", "idol_selfie"],
        "standardCamera": STANDARD_CAMERA_CAPABILITIES,
        "effects": {
            "count": len(creative_items),
            "supportsPipeline": True,
            "maxPipelineSteps": 6,
            "items": creative_items,
        },
        "idolSelfie": {
            "count": len(idol_items),
            "items": idol_items,
        },
        "aiCamera": {
            "enabled": bool(ai_providers),
            "providers": ai_providers or [],
            "count": len(ai_items),
            "items": ai_items,
        },
        "fortune": {
            "count": len(FORTUNE_PRESETS),
            "items": [
                {"id": fid, "name": fname, "group": "fortune", "processing": "filter"}
                for fid, fname in FORTUNE_PRESETS.items()
            ],
        },
        "photobooth": {
            "count": len(pb_items),
            "items": pb_items,
        },
    }
