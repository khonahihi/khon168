"""Chuẩn hóa và dịch nhanh prompt tự nhập tiếng Việt cho AI Camera / AI Filter.

Khi người dùng nhập mô tả ngắn (ví dụ: ``"kính râm"``, ``"tóc hồng"``, ``"áo dài"``),
module này sẽ chuyển sang chỉ dẫn tiếng Anh rõ ràng để mô hình AI chỉnh sửa đúng
chi tiết yêu cầu nhưng vẫn giữ nguyên khuôn mặt, dáng và bối cảnh của người trong ảnh.
"""
from __future__ import annotations

import re
import unicodedata

MAX_CUSTOM_LEN = 120

# Sắp xếp cụm từ dài trước để tránh khớp nhầm từ ngắn hơn
GLOSSARY = sorted(
    {
        "kính râm": "dark sunglasses",
        "kính mát": "dark sunglasses",
        "kính cận": "prescription eyeglasses",
        "kính": "eyeglasses",
        "mắt kính": "eyeglasses",
        "tóc vàng": "blonde hair",
        "tóc hồng": "pastel pink hair",
        "tóc đỏ": "red hair",
        "tóc xanh": "blue hair",
        "tóc bạc": "silver hair",
        "tóc nâu": "brown hair",
        "tóc đen": "black hair",
        "tóc dài": "long hair",
        "tóc ngắn": "short hair",
        "tóc xoăn": "curly hair",
        "tóc uốn": "wavy hair",
        "tóc mái": "bangs",
        "tóc": "hair",
        "râu": "a beard",
        "ria mép": "a moustache",
        "mũ lưỡi trai": "a baseball cap",
        "mũ len": "a knitted beanie",
        "mũ": "a hat",
        "nón lá": "a Vietnamese conical palm-leaf hat",
        "nón": "a hat",
        "áo dài": "a traditional Vietnamese ao dai",
        "áo vest": "a tailored suit jacket",
        "vest": "a tailored suit",
        "áo khoác": "a jacket",
        "áo len": "a knitted sweater",
        "áo sơ mi": "a shirt",
        "áo thun": "a t-shirt",
        "áo": "a top",
        "váy cưới": "a white wedding dress",
        "váy": "a dress",
        "đầm": "a dress",
        "khuyên tai": "earrings",
        "bông tai": "earrings",
        "vòng cổ": "a necklace",
        "dây chuyền": "a necklace",
        "cà vạt": "a necktie",
        "nơ": "a ribbon bow",
        "khăn quàng": "a scarf",
        "son": "lipstick",
        "trang điểm": "natural makeup",
        "tai mèo": "cute cat ears headband",
        "tai thỏ": "cute bunny ears headband",
        "vương miện": "a small crown",
        "vòng hoa": "a flower crown",
        "hoa": "flowers",
        "đỏ": "red",
        "xanh": "blue",
        "vàng": "golden",
        "hồng": "pink",
        "trắng": "white",
        "đen": "black",
        "tím": "purple",
        "đeo": "wearing",
        "đội": "wearing",
        "mặc": "wearing",
        "thêm": "add",
        "và": "and",
        "với": "with",
    }.items(),
    key=lambda kv: -len(kv[0]),
)

KEEP_IDENTITY = (
    "Keep the same person with the same face, identity, expression, pose, framing and background. "
    "Only make this change, photorealistic, matching the photo's lighting. Do not add new people."
)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFC", text).strip().lower()


def translate(text: str) -> str:
    """Chuyển các từ khóa tiếng Việt thông dụng sang tiếng Anh."""
    out = _norm(text)
    for vi, en in GLOSSARY:
        out = re.sub(rf"(?<!\w){re.escape(vi)}(?!\w)", en, out)
    return re.sub(r"\s+", " ", out).strip()


def is_custom_prompt(prompt: str, effect_id: str | None) -> bool:
    """Nhận diện prompt tự nhập ngắn của người dùng (khác với prompt dài của catalog)."""
    text = prompt.strip()
    if effect_id is not None or not 0 < len(text) <= MAX_CUSTOM_LEN:
        return False
    return any(ord(ch) > 127 for ch in text) or len(text.split()) <= 4


def wrap_custom_prompt(prompt: str) -> str:
    """Bọc prompt tự nhập thành chỉ dẫn chỉnh sửa ảnh giữ nguyên khuôn mặt."""
    change = translate(prompt)
    original = _norm(prompt)
    detail = f'{change} (user request: "{original}")' if change != original else change
    return f"Edit this photo of a person: give them {detail}. {KEEP_IDENTITY}"
